"""Unit tests for the WeChat iLink Bot protocol client."""

from __future__ import annotations

import base64
import json

import httpx
import pytest

from wechat_agent_bridge.ilink_client import (
    ILinkClient,
    generate_wechat_uin,
    split_message_chunks,
)


def test_generate_wechat_uin_is_valid_base64_uint32() -> None:
    uin = generate_wechat_uin()
    decoded = base64.b64decode(uin).decode("ascii")
    assert decoded.isdigit()
    value = int(decoded)
    assert 1 <= value <= 0xFFFFFFFF


def test_split_message_chunks_respects_limit() -> None:
    text = "\n".join(f"line-{i}: " + ("a" * 30) for i in range(10))
    chunks = split_message_chunks(text, max_chars=120)
    assert len(chunks) > 1
    assert all(len(c) <= 120 for c in chunks)
    assert "line-0:" in chunks[0]
    assert "line-9:" in chunks[-1]


@pytest.mark.asyncio
async def test_ilink_qr_updates_and_send_message_headers() -> None:
    captured_requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured_requests.append(request)
        if request.url.path == "/ilink/bot/get_bot_qrcode":
            return httpx.Response(
                200,
                json={
                    "qrcode": "qrc_test_123",
                    "qrcode_img_content": "https://weixin.qq.com/x/demo",
                },
            )
        if request.url.path == "/ilink/bot/getupdates":
            return httpx.Response(
                200,
                json={
                    "get_updates_buf": "cursor_2",
                    "msgs": [
                        {
                            "from_user_id": "u_alice@im.wechat",
                            "message_type": 1,
                            "context_token": "ctx_abc",
                            "item_list": [{"type": 1, "text_item": {"text": "你好"}}],
                        },
                        {
                            "from_user_id": "bot@im.wechat",
                            "message_type": 2,
                            "context_token": "ctx_ignore",
                            "item_list": [{"type": 1, "text_item": {"text": "echo"}}],
                        },
                    ],
                },
            )
        if request.url.path == "/ilink/bot/sendmessage":
            return httpx.Response(200, json={"ret": 0})
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as http_client:
        client = ILinkClient(bot_token="secret_tok", http_client=http_client)

        qr = await client.get_bot_qrcode()
        assert qr.qrcode == "qrc_test_123"
        assert qr.qr_svg_data_uri.startswith("data:image/svg+xml;base64,")

        batch = await client.get_updates(get_updates_buf="cursor_1")
        assert batch.next_buf == "cursor_2"
        assert len(batch.messages) == 1
        assert batch.messages[0].from_user_id == "u_alice@im.wechat"
        assert batch.messages[0].text == "你好"
        assert batch.messages[0].context_token == "ctx_abc"

        await client.send_text_message("u_alice@im.wechat", "ctx_abc", "收到！")

    send_req = captured_requests[-1]
    assert send_req.headers["AuthorizationType"] == "ilink_bot_token"
    assert send_req.headers["Authorization"] == "Bearer secret_tok"
    assert "X-WECHAT-UIN" in send_req.headers

    body = json.loads(send_req.content.decode("utf-8"))
    assert body["msg"]["to_user_id"] == "u_alice@im.wechat"
    assert body["msg"]["context_token"] == "ctx_abc"
    assert body["msg"]["message_type"] == 2
    assert body["msg"]["message_state"] == 2
    assert body["msg"]["client_id"]
    assert body["msg"]["item_list"][0]["text_item"]["text"] == "收到！"
