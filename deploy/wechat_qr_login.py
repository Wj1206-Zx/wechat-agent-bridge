#!/usr/bin/env python3
"""Headless terminal QR login helper for WeChat Agent Bridge on Linux / GCP VPS."""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request

import qrcode


def _get_json(url: str, timeout: float = 10.0) -> dict:
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _post_json(url: str, timeout: float = 15.0) -> dict:
    req = urllib.request.Request(url, data=b"{}", method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Render WeChat iLink Bot login QR code directly in an SSH terminal."
    )
    parser.add_argument(
        "--url",
        default="http://127.0.0.1:8765",
        help="Bridge service base URL (default: http://127.0.0.1:8765)",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Disconnect existing WeChat session and request a new QR code.",
    )
    args = parser.parse_args()
    base = args.url.rstrip("/")

    try:
        status = _get_json(f"{base}/api/status")
    except Exception as exc:
        print(f"❌ 无法连接到本地桥接服务 {base}：{exc}")
        print("请先检查服务状态：sudo systemctl status wechat-bridge")
        return 1

    print("🤖 后端状态：", json.dumps(status.get("backends", {}), ensure_ascii=False))

    if args.force and status.get("connection_state") == "connected":
        print("🔄 正在断开旧的微信会话...")
        _post_json(f"{base}/api/wechat/disconnect")
        time.sleep(1.0)
        status = _get_json(f"{base}/api/status")

    if status.get("connection_state") == "connected":
        print(f"✅ 微信已处于连接状态！绑定账号：{status.get('bound_user_id') or '未知'}")
        print("如需重新扫码，请加 --force 参数运行。")
        return 0

    try:
        qr_data = _post_json(f"{base}/api/wechat/qr")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        print(f"❌ 获取二维码失败 (HTTP {exc.code})：{detail}")
        return 1

    payload = str(qr_data.get("qrcode_img_content") or "").strip()
    if not payload:
        print("❌ 服务端未返回二维码内容，请确保项目已更新到最新版本。")
        return 1

    qr = qrcode.QRCode(border=2)
    qr.add_data(payload)
    qr.make(fit=True)

    print("\n📱 请打开手机微信扫一扫下方二维码（建议把终端字体略微调小以便完整显示）：\n")
    qr.print_ascii(invert=True)
    print(f"\n🔗 二维码原始链接：{payload}")
    print("⏳ 正在等待手机扫码确认（按 Ctrl+C 可取消）...")

    last_state = ""
    try:
        for _ in range(150):
            time.sleep(2.0)
            st = _get_json(f"{base}/api/status")
            cs = str(st.get("connection_state") or "")
            if cs != last_state:
                last_state = cs
                if cs == "scanned":
                    print("📲 已扫码，请在手机微信上点击【确认登录】...")
            if cs == "connected":
                print(f"\n🎉 微信扫码授权成功！绑定账号：{st.get('bound_user_id')}")
                print("💾 登录凭证已保存，systemd 服务将在后台 7×24 小时自动运行。")
                print("💬 现在可在微信发送 /status 或 /model he 测试！")
                return 0
            if cs == "disconnected" and not st.get("qr"):
                print("\n⚠️ 二维码已过期，请重新运行本脚本获取新二维码。")
                return 1
            if cs == "error":
                print(f"\n❌ 扫码状态异常：{st.get('last_error')}")
                return 1
    except KeyboardInterrupt:
        print("\n已取消等待。")
        return 130

    print("\n⏱️ 等待扫码超时，请重新运行本脚本。")
    return 1


if __name__ == "__main__":
    sys.exit(main())
