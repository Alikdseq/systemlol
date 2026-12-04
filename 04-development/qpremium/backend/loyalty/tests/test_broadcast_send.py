# -*- coding: utf-8 -*-
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

from django.test import SimpleTestCase, override_settings

from loyalty.broadcast_send import (
    AsyncRateLimiter,
    PendingDelivery,
    _parse_retry_after,
    deliver_broadcast_async,
)
from loyalty.secrets_redact import redact_secrets


class RateLimiterTests(SimpleTestCase):
    def test_limiter_allows_fast_acquires(self):
        async def run():
            limiter = AsyncRateLimiter(200.0)
            for _ in range(10):
                await limiter.acquire()

        asyncio.run(run())

    def test_parse_retry_after_from_json(self):
        resp = MagicMock()
        resp.json.return_value = {"parameters": {"retry_after": 1.5}}
        resp.headers = {}
        self.assertEqual(_parse_retry_after(resp), 1.5)


def _pending(n: int = 5) -> list[PendingDelivery]:
    return [PendingDelivery(id=uuid4(), telegram_id=91000 + i) for i in range(n)]


class BroadcastDeliverAsyncTests(SimpleTestCase):
    def _patch_db(self):
        return patch.multiple(
            "loyalty.broadcast_send",
            _mark_delivery_sent=MagicMock(),
            _mark_delivery_failed=MagicMock(),
            _refresh_broadcast_progress=MagicMock(
                return_value={"sent_count": 0, "failed": 0, "pending": 0, "status": "done"}
            ),
        )

    @override_settings(TELEGRAM_BOT_TOKEN="123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw")
    def test_concurrent_all_sent(self):
        async def ok_post(url, json=None):
            resp = MagicMock()
            resp.status_code = 200
            resp.json = MagicMock(return_value={"ok": True})
            resp.text = ""
            resp.headers = {}
            return resp

        mock_client = MagicMock()
        mock_client.post = AsyncMock(side_effect=ok_post)
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=None)

        pending = _pending(8)
        with self._patch_db(), patch(
            "loyalty.broadcast_send.httpx.AsyncClient", return_value=mock_client
        ):
            result = asyncio.run(
                deliver_broadcast_async(
                    str(uuid4()),
                    "Реклама. Тест",
                    pending,
                    rate_per_sec=200.0,
                    concurrency=8,
                )
            )

        self.assertEqual(result["sent"], 8)
        self.assertEqual(result["failed"], 0)
        self.assertEqual(mock_client.post.await_count, 8)

    @override_settings(TELEGRAM_BOT_TOKEN="123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw")
    def test_429_retries_then_sent(self):
        calls = {"n": 0}

        async def flaky_post(url, json=None):
            calls["n"] += 1
            resp = MagicMock()
            resp.headers = {}
            if calls["n"] == 1:
                resp.status_code = 429
                resp.json = MagicMock(
                    return_value={
                        "ok": False,
                        "error_code": 429,
                        "description": "Too Many Requests",
                        "parameters": {"retry_after": 0.01},
                    }
                )
                resp.text = "Too Many Requests"
            else:
                resp.status_code = 200
                resp.json = MagicMock(return_value={"ok": True})
                resp.text = ""
            return resp

        mock_client = MagicMock()
        mock_client.post = AsyncMock(side_effect=flaky_post)
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=None)

        with self._patch_db(), patch(
            "loyalty.broadcast_send.httpx.AsyncClient", return_value=mock_client
        ):
            result = asyncio.run(
                deliver_broadcast_async(
                    str(uuid4()),
                    "Реклама. Тест",
                    _pending(1),
                    rate_per_sec=200.0,
                    concurrency=1,
                )
            )

        self.assertEqual(result["sent"], 1)
        self.assertEqual(result["failed"], 0)
        self.assertGreaterEqual(calls["n"], 2)

    @override_settings(TELEGRAM_BOT_TOKEN="123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw")
    def test_403_fails_without_token_leak(self):
        token = "123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw"
        failed_errors: list[str] = []

        async def forbidden_post(url, json=None):
            resp = MagicMock()
            resp.status_code = 403
            resp.headers = {}
            resp.json = MagicMock(
                return_value={
                    "ok": False,
                    "error_code": 403,
                    "description": "Forbidden: bot was blocked by the user",
                }
            )
            resp.text = "Forbidden"
            return resp

        def capture_failed(delivery_id, error):
            failed_errors.append(error)

        mock_client = MagicMock()
        mock_client.post = AsyncMock(side_effect=forbidden_post)
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=None)

        with patch("loyalty.broadcast_send._mark_delivery_sent", MagicMock()), patch(
            "loyalty.broadcast_send._mark_delivery_failed", side_effect=capture_failed
        ), patch(
            "loyalty.broadcast_send._refresh_broadcast_progress",
            MagicMock(return_value={"sent_count": 0, "failed": 1, "pending": 0, "status": "done"}),
        ), patch("loyalty.broadcast_send.httpx.AsyncClient", return_value=mock_client):
            result = asyncio.run(
                deliver_broadcast_async(
                    str(uuid4()),
                    "Реклама. Тест",
                    _pending(1),
                    rate_per_sec=200.0,
                    concurrency=1,
                )
            )

        self.assertEqual(result["sent"], 0)
        self.assertEqual(result["failed"], 1)
        self.assertEqual(len(failed_errors), 1)
        err = failed_errors[0]
        self.assertIn("403", err)
        self.assertNotIn(token, err)
        self.assertNotIn("AAHdqTcv", err)
        self.assertNotIn("api.telegram.org/bot", err)

    def test_redact_keeps_httpx_style_safe(self):
        raw = (
            "Client error '403 Forbidden' for url "
            "'https://api.telegram.org/bot123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw/sendMessage'"
        )
        out = redact_secrets(raw)
        self.assertNotIn("AAHdqTcv", out)
        self.assertIn("/bot***:***/", out)

    @override_settings(TELEGRAM_BOT_TOKEN="")
    def test_no_token_marks_failed(self):
        failed = MagicMock()
        with patch("loyalty.broadcast_send._mark_delivery_sent", MagicMock()), patch(
            "loyalty.broadcast_send._mark_delivery_failed", failed
        ), patch(
            "loyalty.broadcast_send._refresh_broadcast_progress",
            MagicMock(return_value={"sent_count": 0, "failed": 2, "pending": 0, "status": "done"}),
        ):
            result = asyncio.run(
                deliver_broadcast_async(
                    str(uuid4()),
                    "Реклама. Тест",
                    _pending(2),
                    rate_per_sec=200.0,
                    concurrency=2,
                )
            )
        self.assertEqual(result["sent"], 0)
        self.assertEqual(result["failed"], 2)
        self.assertEqual(failed.call_count, 2)
        self.assertTrue(all(c.args[1] == "no_token" for c in failed.call_args_list))
