from __future__ import annotations

import json
import unittest

import httpx

from printerwatch.notify import TelegramClient, TelegramError


class TelegramClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_send_message_payload(self) -> None:
        calls: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})

        client = TelegramClient("123:abc")
        await client._client.aclose()
        client._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        try:
            await client.send_message("hello", 42)
        finally:
            await client.aclose()

        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0].url.path, "/bot123:abc/sendMessage")
        body = json.loads(calls[0].content)
        self.assertEqual(body["chat_id"], 42)
        self.assertEqual(body["text"], "hello")

    async def test_telegram_error(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(400, json={"ok": False, "description": "Bad Request"})

        client = TelegramClient("123:abc")
        await client._client.aclose()
        client._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        try:
            with self.assertRaises(TelegramError):
                await client.send_message("hello", 42)
        finally:
            await client.aclose()

    async def test_long_message_split(self) -> None:
        calls: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            return httpx.Response(200, json={"ok": True, "result": {}})

        client = TelegramClient("123:abc")
        await client._client.aclose()
        client._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        try:
            await client.send_message("x" * 9000, 42)
        finally:
            await client.aclose()
        self.assertEqual(len(calls), 3)


if __name__ == "__main__":
    unittest.main()
