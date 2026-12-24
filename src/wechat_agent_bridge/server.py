"""FastAPI web server providing QR login UI, status API, and local WeChat sandbox."""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel

from .bridge_service import BridgeService
from .config import Settings

STATIC_DIR = Path(__file__).parent / "static"


class SandboxSendRequest(BaseModel):
    text: str
    user_id: str = "local-user"


def create_app(
    settings: Settings | None = None,
    project_root: Path | None = None,
) -> FastAPI:
    cfg = settings or Settings()
    service = BridgeService(cfg, project_root=project_root)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        await service.start()
        try:
            yield
        finally:
            await service.shutdown()

    app = FastAPI(
        title="WeChat Agent Bridge",
        version="0.1.0",
        lifespan=lifespan,
    )
    app.state.service = service

    @app.get("/")
    async def index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html")

    @app.get("/api/status")
    async def get_status() -> dict[str, Any]:
        return service.get_status_snapshot()

    @app.post("/api/wechat/qr")
    async def create_wechat_qr() -> dict[str, Any]:
        try:
            qr = await service.start_qr_login()
            return {
                "qrcode": qr.qrcode,
                "qrcode_img_content": qr.qrcode_img_content,
                "qr_svg_data_uri": qr.qr_svg_data_uri,
                "status": service.connection_state,
            }
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"获取微信登录二维码失败：{exc}") from exc

    @app.post("/api/wechat/disconnect")
    async def disconnect_wechat() -> dict[str, str]:
        await service.disconnect()
        return {"status": "disconnected"}

    @app.post("/api/sandbox/send")
    async def sandbox_send(req: SandboxSendRequest) -> dict[str, Any]:
        await service.handle_sandbox_message(user_id=req.user_id, text=req.text)
        return {"ok": True}

    @app.post("/api/sandbox/clear")
    async def sandbox_clear() -> dict[str, Any]:
        service.sandbox_messages["local-user"] = []
        return {"ok": True}

    @app.get("/api/rendered/{filename}")
    async def get_rendered_image(filename: str) -> FileResponse:
        safe_name = Path(filename).name
        target = (service.rendered_dir / safe_name).resolve()
        if not target.is_file() or target.parent != service.rendered_dir:
            raise HTTPException(status_code=404, detail="Image not found")
        return FileResponse(target, media_type="image/png")

    return app
