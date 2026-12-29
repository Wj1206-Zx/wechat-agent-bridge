# WeChat Agent Bridge（微信 IM × AI Agent 桥接器）

通过腾讯官方合规的 **微信 iLink Bot 协议**（`ilinkai.weixin.qq.com`），扫码连接个人微信账号，让你在微信私聊中直接向本地 **Antigravity Agent** 或任意 **OpenAI 兼容大模型 API** 提问、交办任务与多轮追问。

> 支持 `/new` 新建会话、`/stop` 实时中断当前任务、`/backend` 动态切换 AI 引擎，并自带**本地可视化控制台 + 免扫码仿真微信沙盒**。

---

## 系统架构

```mermaid
flowchart LR
    WX["手机个人微信（私聊）"] <-->|HTTPS 长轮询 / sendmessage| IL["腾讯 iLink 网关<br/>ilinkai.weixin.qq.com"]
    IL <-->|getupdates + context_token| BS["BridgeService<br/>扫码鉴权 / 游标持久化 / 重连"]
    UI["Web 控制台 & 仿真微信沙盒<br/>FastAPI + HTML"] <--> BS
    BS --> SM["SessionManager<br/>白名单 / 多轮上下文 / /new & /stop 中断"]
    SM --> B1["AntigravityBackend<br/>本地 agy CLI 子进程"]
    SM --> B2["OpenAICompatibleBackend<br/>OpenAI / Gemini / DeepSeek"]
    SM --> B3["MockBackend<br/>零配置本地演示模式"]
```

---

## 核心特性

* **官方 iLink 协议与多模态接收**：完整实现 `get_bot_qrcode`、`get_qrcode_status`、`getupdates`（长轮询超时零延迟续连、断网/切代理自动重建连接池、401 自动识别失效、游标持久化）、`sendmessage`（防静默丢包 + 超长文本自动分段）；支持接收**文本、微信语音（自动提取 ASR 转文字）、图片（腾讯 CDN AES-128-ECB 自动解密）、表情包与文件附件**。
* **双引擎可插拔架构**：
  * `antigravity`：自动直连本机 **Antigravity Desktop**（无需单独装 `agy` CLI，支持多轮上下文衔接 + 临时单轮会话自动归档防刷屏），也支持 `agy` CLI（`--conversation` 复用会话、`--model` 实时切换模型、`--output-format json`）且 `/stop` 时立即终止子进程。
  * `openai`：支持 OpenAI、Gemini OpenAI 兼容端点、DeepSeek、通义千问等所有 `/chat/completions` 接口，并自动将解密后的微信图片/表情包以多模态 `image_url` 发给视觉模型。
  * `mock`：内置零配置演示模式，输入包含「慢」的文本可模拟长任务并实测 `/stop` 中断。
* **智能高清公式发图与超长分页**：日常聊天直发简洁文字；当回复包含积分、分式、矩阵、上下标等复杂 LaTeX 公式时，自动使用离线 KaTeX + 本地无头浏览器渲染成 **2x Retina 高清排版长图**，超长解答会按纯白段落间隙**自动分页切割**（绝不截断文字或公式，并带微信绿分页圆点指示），逐页通过腾讯 CDN 加密发回微信，彻底避免微信压糊超高竖图。
* **会话持久化与长任务进度播报**：每个微信用户的模型偏好（`/model`）、引擎选择、历史上下文及 CLI 会话 ID 自动原子持久化到 `data/sessions.json`，服务重启不失忆；iLink 层自动按 `message_id` 幂等去重；长耗时任务超过 18 秒后自动播报当前工具阶段（如联网搜索、读图、跑命令），也可随时发 `/progress` 查看。
* **双向防抖与排队**：连发「图片 + 文字」或「文字 + 晚到图片」自动合并为同一轮，执行中到达的新消息自动排队绝不丢弃。* **安全白名单**：默认仅放行扫码绑定的本人微信账号（或 `.env` 中 `ALLOW_FROM` 指定的用户），防止陌生人触发本机 Agent。
* **本地 Web 控制台**：内置本地 SVG 二维码渲染（零外部 CDN 依赖）、连接状态监控、实时消息日志和仿真微信聊天气泡测试区。

---

## 快速开始

### 1. 创建虚拟环境并安装依赖（Python >= 3.11）

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"
```

### 2. 配置环境变量

```powershell
Copy-Item .env.example .env
```

按需编辑 `.env`：
* 想接通用大模型：将 `DEFAULT_BACKEND=openai`，填入 `LLM_API_BASE`、`LLM_API_KEY`、`LLM_MODEL`
* 想接本地 Antigravity CLI：将 `DEFAULT_BACKEND=antigravity`，配置 `AGY_CLI_PATH`
* 想零配置直接体验：保持 `DEFAULT_BACKEND=mock`

### 3. 启动服务

```powershell
wechat-bridge
```

打开浏览器访问 `http://127.0.0.1:8765`：
* 点击 **扫码连接微信**，用手机微信扫码授权即可在私聊中使用。
* 也可以直接在右侧 **微信私聊沙盒** 中测试多轮对话、`/new` 和 `/stop`。

### 4. Windows 开机自启（无黑窗后台常驻）

如果你在本机 Windows 日常使用，可一键注册登录自启（通过 `HKCU\...\Run` 调用 `pythonw.exe` 守护进程，**不弹窗、崩溃自动拉起、重启 Antigravity 桌面端不断线**）：

```powershell
# 注册开机自启并立即在后台启动
.\deploy\windows_autostart.ps1 -Action install

# 日常管理：查看状态 / 看日志 / 重启 / 停止 / 卸载自启
.\deploy\windows_autostart.ps1 -Action status
.\deploy\windows_autostart.ps1 -Action logs
.\deploy\windows_autostart.ps1 -Action restart
.\deploy\windows_autostart.ps1 -Action stop
.\deploy\windows_autostart.ps1 -Action uninstall
```

> 独立后台运行时使用 `agy.exe` CLI（自动继承 Windows 系统代理与已登录的 Google 授权），所有日志轮转写入项目内 `data/logs/bridge.log`。

---

## Google Colab 云端一键部署

[![Open In Colab](https://colab.research.google.com/assets/colab-badge.svg)](https://colab.research.google.com/github/Wj1206-Zx/wechat-agent-bridge/blob/main/deploy/colab_deploy.ipynb)

点击上方按钮即可在 Google Colab 中打开 [deploy/colab_deploy.ipynb](deploy/colab_deploy.ipynb)，按顺序运行单元格完成部署：
1. 自动挂载 Google Drive、安装项目依赖、官方 `agy` CLI 及无头 Chrome + 中文字体（支持高清公式发图）。
2. 执行 `agy login --no-browser` 完成 Google 账号 OAuth 授权。
3. 自动生成 `.env` 并将微信登录凭证持久化到 `Google Drive/wechat-agent-bridge/credentials.json`。
4. 启动桥接服务并在 Colab 单元格内直接显示微信扫码二维码（同时输出 Web 控制台代理链接）。

> 注意：推荐选择 **CPU 运行时**（节省 Compute Units），且不要同时在本机与 Colab 上运行同一个微信 Bot。

---

## Linux 云服务器 / GCP 永久免费 `e2-micro` 7×24 常驻部署

如果你希望**电脑关机后也能全年 7×24 在线**，推荐部署到 Google Cloud 永久免费层 `e2-micro`（`us-west1` / `us-central1` / `us-east1`，Ubuntu 24.04 LTS，**标准永久磁盘 `pd-standard` <= 30GB**）：

```bash
curl -fsSL https://raw.githubusercontent.com/Wj1206-Zx/wechat-agent-bridge/main/deploy/linux_setup.sh | bash
```

脚本会自动完成：创建 2GB Swap（防止 1GB 内存 OOM）、安装依赖与无头 Chrome + 中文字体、安装官方 `agy` CLI、配置并启动 `systemd` 开机自启守护进程。安装完成后按提示执行两步即可上线：

```bash
# 1. 登录 Antigravity CLI（打开链接授权后粘贴授权码）
~/.local/bin/agy login --no-browser

# 2. 在 SSH 终端内直接渲染微信登录二维码并扫码绑定（无需开放 8765 端口）
~/wechat-agent-bridge/.venv/bin/python ~/wechat-agent-bridge/deploy/wechat_qr_login.py
```

---

## 聊天指令速查

| 指令 | 作用 |
| :--- | :--- |
| 直接发消息 | 向当前引擎提问或交办任务（自动维护多轮上下文） |
| `/new` | 立即终止当前任务（如有）并开启全新会话 |
| `/stop` | 立即停止正在执行的 AI 任务 |
| `/progress` | 查看当前正在执行的长任务的耗时与实时工具阶段 |
| `/model <name>` | 实时切换模型（支持 `he` / `he low` / `ne medium` / `ca` / `hy` / `opus` / `sonnet` / `pro` / `flash` / `default`，回复与公式图底部会标注实际模型） |
| `/backend <name>` | 切换当前会话引擎（`antigravity` / `openai` / `mock`） |
| `/status` | 查看会话 ID、当前引擎、轮次与任务状态 |
| `/help` | 查看指令帮助 |

---

## 运行测试

```powershell
pytest -v
```
