"""Command-line entry point for WeChat Agent Bridge."""

from __future__ import annotations

import argparse
import uvicorn

from .config import Settings
from .server import create_app


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="wechat-bridge",
        description="WeChat IM (iLink Bot) to AI Agent Bridge",
    )
    parser.add_argument("--host", default=None, help="Bind host (default from .env)")
    parser.add_argument("--port", type=int, default=None, help="Bind port (default from .env)")
    args = parser.parse_args()

    settings = Settings()
    host = args.host or settings.bridge_host
    port = args.port or settings.bridge_port

    print(f"🚀 WeChat Agent Bridge 启动中：http://{host}:{port}")
    uvicorn.run(create_app(settings=settings), host=host, port=port)


if __name__ == "__main__":
    main()
