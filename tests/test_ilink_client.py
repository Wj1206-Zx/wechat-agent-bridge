"""Unit tests for the WeChat iLink Bot protocol client."""

from __future__ import annotations

import base64
import json

import httpx
import pytest

from wechat_agent_bridge.ilink_client import (
    ILinkClient,
    decrypt_aes128_ecb,
    generate_wechat_uin,
    sniff_media_format,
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


def test_aes128_ecb_decrypt_and_sniff_png() -> None:
    from cryptography.hazmat.primitives import padding as sym_padding
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    raw_png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
    raw_key = b"0123456789abcdef"
    padder = sym_padding.PKCS7(128).padder()
    padded = padder.update(raw_png) + padder.finalize()
    encryptor = Cipher(algorithms.AES(raw_key), modes.ECB()).encryptor()
    ciphertext = encryptor.update(padded) + encryptor.finalize()

    key_b64 = base64.b64encode(raw_key).decode("ascii")
    decrypted = decrypt_aes128_ecb(ciphertext, key_b64)
    assert decrypted == raw_png
    ext, mime = sniff_media_format(decrypted)
    assert ext == ".png"
    assert mime == "image/png"


@pytest.mark.asyncio
async def test_parse_voice_image_sticker_and_file_messages() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "get_updates_buf": "cursor_media",
                "msgs": [
                    {
                        "from_user_id": "u_bob@im.wechat",
                        "message_type": 1,
                        "context_token": "ctx_1",
                        "item_list": [
                            {"type": 3, "voice_item": {"text": "帮我看看今天的新闻"}},
                        ],
                    },
                    {
                        "from_user_id": "u_bob@im.wechat",
                        "message_type": 1,
                        "context_token": "ctx_2",
                        "item_list": [
                            {
                                "type": 2,
                                "image_item": {
                                    "media": {
                                        "encrypt_query_param": "enc_123",
                                        "aes_key": "MDEyMzQ1Njc4OWFiY2RlZg==",
                                    }
                                },
                            },
                            {
                                "type": 99,
                                "emoji_item": {"desc": "大笑"},
                            },
                        ],
                    },
                ],
            },
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as http_client:
        client = ILinkClient(bot_token="tok", http_client=http_client)
        batch = await client.get_updates()

    assert len(batch.messages) == 2
    assert "帮我看看今天的新闻" in batch.messages[0].text
    assert batch.messages[0].attachments[0].kind == "voice"

    assert len(batch.messages[1].attachments) == 2
    assert batch.messages[1].attachments[0].kind == "image"
    assert batch.messages[1].attachments[1].kind == "sticker"
    assert "大笑" in batch.messages[1].text
