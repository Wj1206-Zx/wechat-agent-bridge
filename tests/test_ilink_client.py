"""Unit tests for the WeChat iLink Bot protocol client."""

from __future__ import annotations

import base64
import json
from pathlib import Path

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

    # Also verify 32-char plain hex key (common in WeChat image_item.aeskey)
    key_hex = raw_key.hex()
    assert decrypt_aes128_ecb(ciphertext, key_hex) == raw_png

    # Also verify base64(32-char hex) key
    key_b64_hex = base64.b64encode(key_hex.encode("ascii")).decode("ascii")
    assert decrypt_aes128_ecb(ciphertext, key_b64_hex) == raw_png

    # Also verify plaintext pass-through (unencrypted CDN response)
    assert decrypt_aes128_ecb(raw_png, key_hex) == raw_png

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


@pytest.mark.asyncio
async def test_send_image_message_uploads_encrypted_and_dispatches(tmp_path: Path) -> None:
    png_file = tmp_path / "formula.png"
    raw_png = b"\x89PNG\r\n\x1a\n" + b"\x11" * 40
    png_file.write_bytes(raw_png)

    captured: list[httpx.Request] = []
    uploaded_aes_hex = ""

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal uploaded_aes_hex
        captured.append(request)
        if request.url.path == "/ilink/bot/getuploadurl":
            body = json.loads(request.content.decode("utf-8"))
            assert body["media_type"] == 1
            assert body["no_need_thumb"] is True
            assert body["rawsize"] == len(raw_png)
            uploaded_aes_hex = body["aeskey"]
            assert len(uploaded_aes_hex) == 32
            return httpx.Response(200, json={"upload_param": "up_param_xyz"})
        if request.url.host == "novac2c.cdn.weixin.qq.com":
            # Verify CDN received AES-128-ECB encrypted bytes that decrypt back to raw_png
            decrypted = decrypt_aes128_ecb(request.content, uploaded_aes_hex)
            assert decrypted == raw_png
            return httpx.Response(
                200,
                headers={"x-encrypted-param": "enc_cdn_ref_999"},
                content=b"",
            )
        if request.url.path == "/ilink/bot/sendmessage":
            body = json.loads(request.content.decode("utf-8"))
            item = body["msg"]["item_list"][0]
            assert item["type"] == 2
            assert item["image_item"]["media"]["encrypt_query_param"] == "enc_cdn_ref_999"
            assert item["image_item"]["media"]["encrypt_type"] == 1
            assert base64.b64decode(item["image_item"]["media"]["aes_key"]).decode("ascii") == uploaded_aes_hex
            return httpx.Response(200, json={"ret": 0})
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as http_client:
        client = ILinkClient(bot_token="tok", http_client=http_client)
        res = await client.send_image_message("u_alice@im.wechat", "ctx_1", png_file)

    assert res == {"ret": 0}
    assert len(captured) == 3


@pytest.mark.asyncio
async def test_get_typing_ticket_cached_and_send_typing() -> None:
    calls: list[tuple[str, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        calls.append((request.url.path, body))
        if request.url.path == "/ilink/bot/getconfig":
            return httpx.Response(200, json={"ret": 0, "typing_ticket": "ticket_xyz"})
        if request.url.path == "/ilink/bot/sendtyping":
            return httpx.Response(200, json={"ret": 0})
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as http_client:
        client = ILinkClient(bot_token="tok", http_client=http_client)
        await client.send_typing("u1@im.wechat", "ctx_1", typing=True)
        await client.send_typing("u1@im.wechat", "ctx_1", typing=False)

    assert [c[0] for c in calls] == [
        "/ilink/bot/getconfig",
        "/ilink/bot/sendtyping",
        "/ilink/bot/sendtyping",
    ]
    assert calls[1][1]["status"] == 1
    assert calls[2][1]["status"] == 2
    assert calls[1][1]["typing_ticket"] == "ticket_xyz"
