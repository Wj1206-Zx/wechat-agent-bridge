"""Local Antigravity backend supporting both Desktop LS API and `agy` CLI."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import urllib.request
from pathlib import Path
from typing import Any

import httpx

from .base import AgentBackend, BackendReply, ChatMessage, MediaAttachment, ProgressCallback

logger = logging.getLogger(__name__)

_FAMILY_ALIAS_MAP: dict[str, tuple[str, str, str]] = {
    # alias -> (model_prefix, default_effort, fallback_tier)
    "he": ("gemini-helium", "high", "flash"),
    "helium": ("gemini-helium", "high", "flash"),
    "ne": ("gemini-4-neon", "high", "pro"),
    "neon": ("gemini-4-neon", "high", "pro"),
    "ca": ("gemini-4-carbon", "high", "pro"),
    "carbon": ("gemini-4-carbon", "high", "pro"),
    "hy": ("gemini-4-hydrogen", "high", "flash"),
    "hydrogen": ("gemini-4-hydrogen", "high", "flash"),
    "opus": ("claude-opus-5-5", "high", "pro"),
    "sonnet": ("claude-sonnet-5-5", "high", "pro"),
}

_TIER_ALIASES: set[str] = {"flash", "flash_lite", "pro"}

_EFFORT_ALIASES: dict[str, str] = {
    "low": "low",
    "med": "medium",
    "medium": "medium",
    "high": "high",
    "xhigh": "xhigh",
    "extra_high": "xhigh",
    "extra-high": "xhigh",
}


def _match_available_model_from_error(preferred_model: str, error_text: str) -> str | None:
    """Parse Antigravity 400 error text and return the best matching available model."""
    m = re.search(r"available models:\s*([^\n\"]+)", error_text, flags=re.IGNORECASE)
    if not m:
        return None
    raw_list = re.sub(r"\s*\(error ID:.*$", "", m.group(1), flags=re.IGNORECASE).strip()
    available = [item.strip().strip('"\',.;') for item in raw_list.split(",") if item.strip()]
    if not available:
        return None

    low_pref = preferred_model.strip().lower()
    for cand in available:
        if cand.lower() == low_pref:
            return cand

    # Derive family prefix by stripping trailing effort suffix if present
    prefix = re.sub(r"-(?:xhigh|extra_high|extra-high|high|medium|low)$", "", low_pref)
    matches = [cand for cand in available if cand.lower().startswith(f"{prefix}-")]
    if not matches:
        matches = [cand for cand in available if cand.lower().startswith(prefix)]
    if not matches:
        return None

    for suffix in ("-high", "-medium", "-low"):
        for cand in matches:
            if cand.lower().endswith(suffix):
                return cand
    return matches[0]


def format_antigravity_model_label(raw_model: str) -> str:
    """Format a raw Antigravity model ID into a clear badge showing he/ne/ca/hy or Claude."""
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
    elif "claude-opus" in low:
        family = "Claude Opus"
    elif "claude-sonnet" in low:
        family = "Claude Sonnet"

    if family:
        return f"Antigravity · {family}" + (f" · {tier}" if tier else "")
    return f"Antigravity · {m}"


def describe_tool_progress(tool_name: str, args: dict[str, Any] | None = None) -> str:
    """Translate an Antigravity tool call into a concise, user-friendly Chinese progress label."""
    name = (tool_name or "").strip().lower()
    raw_args = args or {}

    if name == "search_web":
        q = str(raw_args.get("query") or "").strip().strip('"').strip("'")
        if q:
            short = q[:24] + ("…" if len(q) > 24 else "")
            return f"🔍 正在联网检索：{short}"
        return "🔍 正在联网检索资料"
    if name == "read_file":
        path_str = str(raw_args.get("Path") or raw_args.get("path") or "").lower()
        if path_str.endswith((".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp")):
            return "🖼️ 正在查看图片内容"
        return "📄 正在读取文件内容"
    if name in ("run_command", "mcp_agy-fast_fast_run_checks"):
        return "⚙️ 正在运行命令与检查"
    if name in ("edit_file", "write_file", "mcp_agy-fast_fast_apply_edits"):
        return "✏️ 正在编辑文件"
    if name in ("mcp_agy-fast_fast_batch_search", "mcp_agy-fast_fast_quick_outline", "mcp_agy-fast_fast_read_slices"):
        return "🔎 正在检索项目代码"
    if name == "invoke_subagent":
        role = str(raw_args.get("Role") or raw_args.get("role") or "").strip()
        return f"🤖 正在调用子 Agent（{role}）" if role else "🤖 正在调用子 Agent 协作处理"
    if name == "update_focus":
        focus = str(raw_args.get("focus") or "").strip()
        if focus:
            return f"🎯 {focus[:36]}"
    if name:
        return f"🛠️ 正在调用工具（{tool_name}）"
    return "🧠 正在思考分析中"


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
        # Maps WeChat session_id -> CLI conversation ID for `--conversation` reuse
        self._cli_conversations: dict[str, str] = {}

    def on_session_reset(self, session_id: str) -> None:
        self._cli_conversations.pop(session_id, None)

    def export_state(self) -> dict[str, Any]:
        return {"cli_conversations": dict(self._cli_conversations)}

    def load_state(self, state: dict[str, Any]) -> None:
        convs = state.get("cli_conversations")
        if isinstance(convs, dict):
            self._cli_conversations = {
                str(k): str(v) for k, v in convs.items() if k and v
            }

    def _has_desktop_ls(self) -> bool:
        return bool(self.ls_address and self.csrf_token)

    def _resolve_binary(self) -> str | None:
        if Path(self.cli_path).is_file():
            return self.cli_path
        found = shutil.which(self.cli_path)
        if found:
            return found
        if self.cli_path == "agy":
            for candidate in (
                Path("D:/tools/agy/agy.exe"),
                Path.home() / ".local" / "bin" / "agy",
                Path.home() / "AppData" / "Local" / "agy" / "bin" / "agy.exe",
            ):
                if candidate.is_file():
                    return str(candidate)
        return None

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
        raw = requested.strip()
        low = raw.lower()
        if low in _TIER_ALIASES:
            return low, low

        # Support space- or hyphen-separated alias + effort, e.g. "he low", "he-med", "ne xhigh"
        tokens = [t for t in re.split(r"[\s]+", low) if t]
        if len(tokens) == 1 and "-" in tokens[0]:
            head, tail = tokens[0].rsplit("-", 1)
            if head in _FAMILY_ALIAS_MAP and tail in _EFFORT_ALIASES:
                tokens = [head, tail]

        if tokens and tokens[0] in _FAMILY_ALIAS_MAP:
            prefix, default_effort, fallback_tier = _FAMILY_ALIAS_MAP[tokens[0]]
            effort = default_effort
            if len(tokens) >= 2 and tokens[1] in _EFFORT_ALIASES:
                effort = _EFFORT_ALIASES[tokens[1]]
            return f"{prefix}-{effort}", fallback_tier

        return raw, "flash"

    @classmethod
    def _resolve_cli_model(cls, model_override: str | None) -> str | None:
        """Resolve a user model override into an `agy --model` slug (or None for CLI default)."""
        if not model_override or not model_override.strip():
            return None
        preferred, _ = cls._resolve_model_target(model_override)
        tier_to_cli = {
            "flash": "gemini-4-hydrogen-high",
            "flash_lite": "gemini-3.5-flash-lite",
            "pro": "gemini-4-neon-high",
        }
        return tier_to_cli.get(preferred, preferred)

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
        on_progress: ProgressCallback | None = None,
    ) -> BackendReply:
        full_prompt = self._build_context_prompt(prompt, history, attachments or [])
        target_model = (model_override or self.model or "flash").strip()
        if self._has_desktop_ls():
            return await self._run_via_desktop_ls(
                session_id,
                full_prompt,
                target_model,
                on_progress=on_progress,
            )
        binary = self._resolve_binary()
        if binary:
            return await self._run_via_cli(
                session_id=session_id,
                binary=binary,
                raw_prompt=prompt,
                full_prompt=full_prompt,
                attachments=attachments or [],
                model_override=model_override,
                on_progress=on_progress,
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
        on_progress: ProgressCallback | None = None,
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
            if resp.status_code >= 400:
                err_text = resp.text
                logger.warning(
                    "CreateConversation rejected model %r (HTTP %s): %s",
                    preferred_model,
                    resp.status_code,
                    err_text[:500],
                )
                matched = _match_available_model_from_error(preferred_model, err_text)
                if matched and matched != preferred_model:
                    resp = await client.post(
                        f"{base}/CreateConversation",
                        headers=headers,
                        json=_make_create_body(matched),
                    )
                    if resp.status_code >= 400:
                        logger.warning(
                            "CreateConversation rejected matched model %r (HTTP %s): %s",
                            matched,
                            resp.status_code,
                            resp.text[:500],
                        )
                if resp.status_code >= 400 and fallback_tier != preferred_model:
                    logger.warning(
                        "Falling back to tier %r after model %r failed",
                        fallback_tier,
                        preferred_model,
                    )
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
            last_stage = ""
            try:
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
                    if on_progress is not None:
                        stage = self._read_live_progress(conv_id)
                        if stage and stage != last_stage:
                            last_stage = stage
                            try:
                                await on_progress(stage)
                            except Exception:
                                pass
                else:
                    return BackendReply(
                        text=f"⏱️ Antigravity 任务执行超过 {self.timeout_seconds} 秒，请在桌面端查看会话 {conv_id[:8]}。",
                        model_label=format_antigravity_model_label(preferred_model),
                    )
            except asyncio.CancelledError:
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
                raise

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

    def _read_live_progress(self, conv_id: str) -> str:
        """Inspect transcript.jsonl to derive a human-readable current execution stage."""
        transcript = (
            self.app_data_dir
            / "brain"
            / conv_id
            / ".system_generated"
            / "logs"
            / "transcript.jsonl"
        )
        if not transcript.exists():
            return ""
        last_planner: dict[str, Any] | None = None
        try:
            for line in transcript.read_text(encoding="utf-8", errors="replace").splitlines():
                s = line.strip()
                if not s:
                    continue
                try:
                    entry = json.loads(s)
                except json.JSONDecodeError:
                    continue
                if entry.get("type") == "PLANNER_RESPONSE":
                    last_planner = entry
        except Exception:
            return ""

        if not last_planner:
            return "🧠 正在思考分析中"
        tool_calls = last_planner.get("tool_calls")
        if isinstance(tool_calls, list) and tool_calls:
            latest_call = tool_calls[-1]
            if isinstance(latest_call, dict):
                return describe_tool_progress(
                    str(latest_call.get("name") or ""),
                    latest_call.get("args") if isinstance(latest_call.get("args"), dict) else None,
                )
        if last_planner.get("content") or last_planner.get("thinking"):
            return "✍️ 正在整理最终回复"
        return "🧠 正在思考分析中"

    @staticmethod
    def _build_cli_followup_prompt(
        prompt: str,
        attachments: list[MediaAttachment],
    ) -> str:
        lines = [prompt]
        media_notes: list[str] = []
        for att in attachments:
            if att.local_path:
                media_notes.append(f"- [{att.kind}] 本地文件绝对路径：`{att.local_path}`")
            elif att.transcript:
                media_notes.append(f"- [{att.kind}] 内容：{att.transcript}")
        if media_notes:
            lines.append(
                "【附带的微信媒体文件（请务必先调用 read_file 工具直接读取上述绝对路径的图片/文件内容后再作答）】"
            )
            lines.extend(media_notes)
        lines.append(
            "【微信回复格式要求】日常文字对话请保持简洁清晰；"
            "若涉及数学公式推导，请直接使用标准 Markdown 与 LaTeX（$...$、$$...$$）。"
        )
        return "\n".join(lines)

    @staticmethod
    def _parse_cli_json_output(out_text: str) -> tuple[str, str, str, str]:
        """Parse `agy --output-format json` stdout into (response, conversation_id, status, error)."""
        text = out_text.strip()
        if not text:
            return "", "", "", ""
        candidates = [text]
        # Sometimes non-JSON preamble precedes the final JSON line
        for line in reversed(text.splitlines()):
            s = line.strip()
            if s.startswith("{") and s.endswith("}"):
                candidates.append(s)
                break
        for cand in candidates:
            try:
                data = json.loads(cand)
            except json.JSONDecodeError:
                continue
            if isinstance(data, dict) and any(
                k in data for k in ("response", "conversation_id", "status", "error")
            ):
                return (
                    str(data.get("response") or "").strip(),
                    str(data.get("conversation_id") or "").strip(),
                    str(data.get("status") or "").strip(),
                    str(data.get("error") or "").strip(),
                )
        return text, "", "SUCCESS", ""

    @staticmethod
    def _build_cli_env(base_env: dict[str, str] | None = None) -> dict[str, str]:
        """Build subprocess env for `agy`, inheriting live OS system proxy when unset."""
        env = dict(os.environ if base_env is None else base_env)
        has_http = bool(env.get("HTTP_PROXY") or env.get("http_proxy"))
        has_https = bool(env.get("HTTPS_PROXY") or env.get("https_proxy"))
        if not (has_http and has_https):
            try:
                sys_proxies = urllib.request.getproxies()
            except Exception:
                sys_proxies = {}
            http_proxy = sys_proxies.get("http") or ""
            https_proxy = sys_proxies.get("https") or http_proxy
            injected = False
            if http_proxy and not has_http:
                env["HTTP_PROXY"] = http_proxy
                env["http_proxy"] = http_proxy
                injected = True
            if https_proxy and not has_https:
                env["HTTPS_PROXY"] = https_proxy
                env["https_proxy"] = https_proxy
                injected = True
            if injected and not (env.get("NO_PROXY") or env.get("no_proxy")):
                env["NO_PROXY"] = "localhost,127.0.0.1,::1"
                env["no_proxy"] = "localhost,127.0.0.1,::1"
        return env

    @staticmethod
    def _subprocess_kwargs() -> dict[str, Any]:
        if sys.platform == "win32":
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            if flags:
                return {"creationflags": flags}
        return {}

    async def _exec_cli_command(
        self,
        cmd: list[str],
        on_progress: ProgressCallback | None = None,
    ) -> tuple[int, str, str]:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=self.workdir or None,
            env=self._build_cli_env(),
            **self._subprocess_kwargs(),
        )
        if on_progress is None or getattr(proc, "stdout", None) is None:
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
                return -1, "", f"TIMEOUT:{self.timeout_seconds}"
            return (
                proc.returncode or 0,
                stdout.decode("utf-8", errors="replace").strip(),
                stderr.decode("utf-8", errors="replace").strip(),
            )

        lines: list[str] = []
        last_stage = ""

        async def _stream_stdout() -> None:
            nonlocal last_stage
            assert proc.stdout is not None
            while True:
                raw_line = await proc.stdout.readline()
                if not raw_line:
                    break
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                lines.append(line)
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(ev, dict) and ev.get("event") == "step_update":
                    upd = ev.get("step_update") or {}
                    step_type = str(upd.get("step_type") or "")
                    stage = ""
                    if step_type == "tool":
                        tool_info = upd.get("tool_info") if isinstance(upd.get("tool_info"), dict) else {}
                        stage = describe_tool_progress(
                            str(upd.get("tool_name") or tool_info.get("name") or ""),
                            tool_info.get("parameters") if isinstance(tool_info.get("parameters"), dict) else None,
                        )
                    elif step_type == "agent_response":
                        stage = "✍️ 正在生成回复"
                    if stage and stage != last_stage:
                        last_stage = stage
                        try:
                            await on_progress(stage)
                        except Exception:
                            pass

        async def _collect() -> tuple[bytes, int]:
            assert proc.stderr is not None
            _, err_bytes = await asyncio.gather(_stream_stdout(), proc.stderr.read())
            rc = await proc.wait()
            return err_bytes, rc

        try:
            err_bytes, rc = await asyncio.wait_for(_collect(), timeout=self.timeout_seconds)
        except asyncio.CancelledError:
            await self._terminate_process(proc)
            raise
        except asyncio.TimeoutError:
            await self._terminate_process(proc)
            return -1, "", f"TIMEOUT:{self.timeout_seconds}"

        # Extract terminal `result` payload if stream-json emitted one
        final_out = "\n".join(lines).strip()
        for line in reversed(lines):
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(ev, dict) and ev.get("event") == "result" and isinstance(ev.get("result"), dict):
                final_out = json.dumps(ev["result"], ensure_ascii=False)
                break
        return (
            rc or 0,
            final_out,
            err_bytes.decode("utf-8", errors="replace").strip(),
        )

    async def _run_via_cli(
        self,
        session_id: str,
        binary: str,
        raw_prompt: str,
        full_prompt: str,
        attachments: list[MediaAttachment],
        model_override: str | None = None,
        on_progress: ProgressCallback | None = None,
    ) -> BackendReply:
        existing_conv = self._cli_conversations.get(session_id)
        turn_prompt = (
            self._build_cli_followup_prompt(raw_prompt, attachments)
            if existing_conv
            else full_prompt
        )
        cli_model = self._resolve_cli_model(model_override)
        output_fmt = "stream-json" if on_progress is not None else "json"

        def _build_cmd(model_slug: str | None) -> list[str]:
            cmd = [
                binary,
                "-p",
                turn_prompt,
                "--output-format",
                output_fmt,
                "--dangerously-skip-permissions",
            ]
            if existing_conv:
                cmd.extend(["--conversation", existing_conv])
            if model_slug:
                cmd.extend(["--model", model_slug])
            return cmd

        rc, out_text, err_text = await self._exec_cli_command(
            _build_cmd(cli_model),
            on_progress=on_progress,
        )
        if rc == -1 and err_text.startswith("TIMEOUT:"):
            return BackendReply(
                text=f"⏱️ Antigravity 任务执行超过 {self.timeout_seconds} 秒，已自动终止。",
                model_label=format_antigravity_model_label(cli_model or ""),
                raw_model=cli_model or "",
            )

        response, conv_id, status, json_err = self._parse_cli_json_output(out_text)
        err_combined = json_err or err_text

        # If a pinned model isn't recognized by this CLI account, retry once with CLI default
        if (rc != 0 or (status and status != "SUCCESS")) and cli_model and "model" in err_combined.lower():
            logger.warning(
                "agy CLI rejected model %r (%s); retrying with CLI default model",
                cli_model,
                err_combined[:300],
            )
            cli_model = None
            rc, out_text, err_text = await self._exec_cli_command(
                _build_cmd(None),
                on_progress=on_progress,
            )
            if rc == -1 and err_text.startswith("TIMEOUT:"):
                return BackendReply(
                    text=f"⏱️ Antigravity 任务执行超过 {self.timeout_seconds} 秒，已自动终止。",
                    model_label="Antigravity",
                )
            response, conv_id, status, json_err = self._parse_cli_json_output(out_text)
            err_combined = json_err or err_text

        if conv_id:
            self._cli_conversations[session_id] = conv_id

        if rc != 0 or (status and status != "SUCCESS"):
            detail = err_combined or out_text or f"exit code {rc}"
            if "auth" in detail.lower() or "login" in detail.lower():
                login_cmd = "agy login" if sys.platform == "win32" else "agy login --no-browser"
                return BackendReply(
                    text=(
                        "🔐 Antigravity CLI 尚未登录或授权已过期。\n"
                        f"请在本机终端执行 `{login_cmd}` 完成 Google 账号登录后重试。"
                    ),
                    model_label="Antigravity",
                )
            return BackendReply(
                text=f"❌ Antigravity 执行失败：\n{detail[:1000]}",
                model_label=format_antigravity_model_label(cli_model or ""),
                raw_model=cli_model or "",
            )

        actual_model = ""
        if conv_id:
            _, actual_model = self._read_last_assistant_reply(conv_id)
        effective_model = actual_model or cli_model or ""
        return BackendReply(
            text=response or "（Antigravity 已执行完成，但未返回文本输出）",
            model_label=format_antigravity_model_label(effective_model),
            raw_model=effective_model,
        )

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
