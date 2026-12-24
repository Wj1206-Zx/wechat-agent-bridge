#!/usr/bin/env bash
# One-click 24/7 setup for WeChat Agent Bridge on Linux / GCP Always Free e2-micro (Ubuntu 24.04 / Debian 12)
set -euo pipefail

REPO_URL="${REPO_URL:-https://github.com/Wj1206-Zx/wechat-agent-bridge.git}"
INSTALL_DIR="${INSTALL_DIR:-$HOME/wechat-agent-bridge}"
SERVICE_NAME="wechat-bridge"
RUN_USER="${SUDO_USER:-$USER}"
RUN_HOME="$(eval echo "~${RUN_USER}")"

echo "============================================================"
echo "  WeChat Agent Bridge — Linux / GCP e2-micro 一键部署脚本"
echo "============================================================"
echo "安装用户: ${RUN_USER} | 安装目录: ${INSTALL_DIR}"

# 1. Configure 2 GB swap on low-RAM VMs (critical for GCP e2-micro 1 GB RAM)
if ! swapon --show | grep -q .; then
  echo ""
  echo "[1/6] 检测到未启用 Swap，正在创建 2GB 交换空间（防止 1GB 内存 OOM）..."
  if command -v fallocate >/dev/null 2>&1; then
    sudo fallocate -l 2G /swapfile
  else
    sudo dd if=/dev/zero of=/swapfile bs=1M count=2048 status=progress
  fi
  sudo chmod 600 /swapfile
  sudo mkswap /swapfile >/dev/null
  sudo swapon /swapfile
  if ! grep -q '^/swapfile ' /etc/fstab; then
    echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab >/dev/null
  fi
  sudo sysctl -w vm.swappiness=20 >/dev/null || true
  echo "✅ 2GB Swap 已启用"
else
  echo "[1/6] Swap 已存在，跳过创建"
fi

# 2. Install base packages, Python 3.11+, Noto CJK fonts, and headless Google Chrome
echo ""
echo "[2/6] 安装基础依赖、中文字体与无头 Chrome（用于高清公式发图）..."
sudo apt-get update -qq
sudo apt-get install -y -qq git curl wget ca-certificates python3 python3-venv python3-pip fonts-noto-cjk

PY_VER="$(python3 -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')"
if ! python3 -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)'; then
  echo "❌ 当前系统 Python 版本为 ${PY_VER}，需要 Python >= 3.11（推荐使用 Ubuntu 24.04 LTS 或 Debian 12）。"
  exit 1
fi
echo "✅ Python ${PY_VER} 满足要求"

if ! command -v google-chrome >/dev/null 2>&1; then
  echo "🖼️ 下载并安装 Google Chrome Stable (.deb)..."
  wget -q -O /tmp/google-chrome-stable.deb https://dl.google.com/linux/direct/google-chrome-stable_current_amd64.deb
  sudo apt-get install -y -qq /tmp/google-chrome-stable.deb
  rm -f /tmp/google-chrome-stable.deb
fi
echo "✅ 浏览器就绪: $(command -v google-chrome || command -v chromium || echo '未安装')"

# 3. Clone or update repository and install Python virtual environment
echo ""
echo "[3/6] 拉取项目代码并安装虚拟环境..."
if [ -d "${INSTALL_DIR}/.git" ]; then
  git -C "${INSTALL_DIR}" pull --ff-only
else
  git clone "${REPO_URL}" "${INSTALL_DIR}"
fi

python3 -m venv "${INSTALL_DIR}/.venv"
"${INSTALL_DIR}/.venv/bin/pip" install -q --upgrade pip
"${INSTALL_DIR}/.venv/bin/pip" install -q -e "${INSTALL_DIR}"
echo "✅ 项目依赖安装完成"

# 4. Install official Antigravity CLI (agy)
echo ""
echo "[4/6] 安装官方 Antigravity CLI (agy)..."
AGY_BIN="${RUN_HOME}/.local/bin/agy"
if [ ! -x "${AGY_BIN}" ]; then
  curl -fsSL https://antigravity.google/cli/install.sh | bash
fi
export PATH="${RUN_HOME}/.local/bin:${PATH}"
if ! grep -q '\.local/bin' "${RUN_HOME}/.bashrc" 2>/dev/null; then
  echo 'export PATH="$HOME/.local/bin:$PATH"' >> "${RUN_HOME}/.bashrc"
fi

# Configure headless auto-mode settings for agy
mkdir -p "${RUN_HOME}/.gemini/antigravity-cli"
python3 - "${RUN_HOME}/.gemini/antigravity-cli/settings.json" <<'PYEOF'
import json, pathlib, sys
p = pathlib.Path(sys.argv[1])
data = {}
if p.exists():
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        data = {}
data.setdefault("agentMode", "auto")
p.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
PYEOF
echo "✅ Antigravity CLI: $("${AGY_BIN}" --version 2>&1 || echo '已安装')"

# 5. Create .env if absent
echo ""
echo "[5/6] 检查并生成 .env 配置..."
ENV_FILE="${INSTALL_DIR}/.env"
if [ ! -f "${ENV_FILE}" ]; then
  cat > "${ENV_FILE}" <<EOF
BRIDGE_HOST=127.0.0.1
BRIDGE_PORT=8765
DEFAULT_BACKEND=antigravity
AGY_CLI_PATH=${AGY_BIN}
AGY_WORKDIR=${INSTALL_DIR}
AGY_TIMEOUT_SECONDS=300
CREDENTIALS_FILE=data/credentials.json
MEDIA_DIR=data/media
MATH_IMAGE_ENABLED=true
ALLOW_FROM=
LLM_API_BASE=https://generativelanguage.googleapis.com/v1beta/openai
LLM_API_KEY=
LLM_MODEL=gemini-2.5-flash
EOF
  echo "✅ 已生成默认配置 ${ENV_FILE}"
else
  echo "ℹ️ 检测到已有 ${ENV_FILE}，保留原配置"
fi

# 6. Install & start systemd service for 24/7 operation
echo ""
echo "[6/6] 配置并启动 systemd 后台守护服务 (${SERVICE_NAME}.service)..."
sudo tee "/etc/systemd/system/${SERVICE_NAME}.service" >/dev/null <<EOF
[Unit]
Description=WeChat Agent Bridge (iLink Bot x Antigravity)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=${RUN_USER}
WorkingDirectory=${INSTALL_DIR}
Environment=HOME=${RUN_HOME}
Environment=PATH=${RUN_HOME}/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
Environment=PYTHONUNBUFFERED=1
ExecStart=${INSTALL_DIR}/.venv/bin/wechat-bridge --host 127.0.0.1 --port 8765
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable --now "${SERVICE_NAME}"
sleep 2
sudo systemctl --no-pager -l status "${SERVICE_NAME}" | head -n 15 || true

echo ""
echo "============================================================"
echo "🎉 安装完成！接下来只需在终端执行以下 2 步即可 7×24 上线："
echo ""
echo "  第 1 步（登录 Google Antigravity CLI）："
echo "    ~/.local/bin/agy login --no-browser"
echo ""
echo "  第 2 步（在终端直接弹出二维码并用手机微信扫码）："
echo "    ${INSTALL_DIR}/.venv/bin/python ${INSTALL_DIR}/deploy/wechat_qr_login.py"
echo ""
echo "常用运维命令："
echo "  查看实时日志: journalctl -u ${SERVICE_NAME} -f"
echo "  重启服务:     sudo systemctl restart ${SERVICE_NAME}"
echo "  查看状态:     sudo systemctl status ${SERVICE_NAME}"
echo "============================================================"
