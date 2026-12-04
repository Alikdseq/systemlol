# -*- coding: utf-8 -*-
"""Fast parallel Telegram broadcast delivery (≤~28 msg/s, concurrency capped)."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import httpx
from django.conf import settings
from django.utils import timezone

from loyalty.secrets_redact import redact_secrets

logger = logging.getLogger(__name__)

# Telegram free bulk ~30/s — stay slightly under.
BROADCAST_RATE_PER_SEC = 28.0
BROADCAST_CONCURRENCY = 25
BROADCAST_HTTP_TIMEOUT = httpx.Timeout(5.0, connect=5.0)
BROADCAST_PROGRESS_EVERY = 25
BROADCAST_TRANSPORT_RETRIES = 2
BROADCAST_MAX_FLOOD_RETRIES = 5


@dataclass(frozen=True)
class PendingDelivery:
    id: UUID
    telegram_id: int


class AsyncRateLimiter:
    """Token-bucket limiter for asyncio senders."""

    def __init__(self, rate_per_sec: float) -> None:
        self.rate = max(0.1, float(rate_per_sec))
        self._tokens = self.rate
        self._updated = time.monotonic()
        self._lock = asyncio.Lock()

    async def acquire(self) -> None:
        async with self._lock:
            while True:
                now = time.monotonic()
                elapsed = now - self._updated
                self._tokens = min(self.rate, self._tokens + elapsed * self.rate)
                self._updated = now
                if self._tokens >= 1.0:
                    self._tokens -= 1.0
                    return
                wait = (1.0 - self._tokens) / self.rate
                await asyncio.sleep(wait)


def _parse_retry_after(resp: httpx.Response) -> float:
    try:
        body = resp.json()
        params = body.get("parameters") or {}
        if "retry_after" in params:
            return float(params["retry_after"])
    except Exception:  # noqa: BLE001
        pass
    header = resp.headers.get("Retry-After")
    if header:
        try:
            return float(header)
        except ValueError:
            pass
    return 1.0


def _error_description(resp: httpx.Response) -> str:
    try:
        body = resp.json()
        desc = str(body.get("description") or body.get("error_code") or "")
    except Exception:  # noqa: BLE001
        desc = (resp.text or "")[:200]
    return redact_secrets(desc) or f"HTTP {resp.status_code}"


async def _post_send_message(
    client: httpx.AsyncClient,
    url: str,
    telegram_id: int,
    text: str,
) -> None:
    """POST sendMessage. Raises RuntimeError with safe message (no token)."""
    payload = {
        "chat_id": int(telegram_id),
        "text": text,
        "disable_web_page_preview": True,
    }
    flood_tries = 0
    transport_tries = 0
    while True:
        try:
            resp = await client.post(url, json=payload)
        except httpx.HTTPError as exc:
            transport_tries += 1
            if transport_tries > BROADCAST_TRANSPORT_RETRIES:
                raise RuntimeError(
                    redact_secrets(f"telegram transport: {type(exc).__name__}: {exc}")
                ) from None
            await asyncio.sleep(0.35 * transport_tries)
            continue

        if resp.status_code == 429:
            flood_tries += 1
            if flood_tries > BROADCAST_MAX_FLOOD_RETRIES:
                raise RuntimeError(f"telegram HTTP 429: {_error_description(resp)}")
            await asyncio.sleep(_parse_retry_after(resp))
            continue

        if resp.status_code >= 400:
            raise RuntimeError(f"telegram HTTP {resp.status_code}: {_error_description(resp)}")

        try:
            data = resp.json()
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(f"telegram invalid json: {type(exc).__name__}") from None
        if not data.get("ok"):
            raise RuntimeError(redact_secrets(f"telegram api error: {data}"))
        return


def _refresh_broadcast_progress(broadcast_id: str, *, status: str, failed_run: int) -> dict[str, Any]:
    from loyalty.models import Broadcast, BroadcastDelivery

    broadcast = Broadcast.objects.get(pk=broadcast_id)
    sent_total = BroadcastDelivery.objects.filter(
        broadcast=broadcast, status=BroadcastDelivery.Status.SENT
    ).count()
    failed_total = BroadcastDelivery.objects.filter(
        broadcast=broadcast, status=BroadcastDelivery.Status.FAILED
    ).count()
    pending_total = BroadcastDelivery.objects.filter(
        broadcast=broadcast, status=BroadcastDelivery.Status.PENDING
    ).count()
    meta = dict(broadcast.meta or {})
    meta["status"] = status
    meta["failed"] = failed_total
    meta["failed_run"] = failed_run
    meta["pending"] = pending_total
    broadcast.sent_count = sent_total
    broadcast.meta = meta
    broadcast.save(update_fields=["sent_count", "meta"])
    return {
        "sent_count": sent_total,
        "failed": failed_total,
        "pending": pending_total,
        "status": status,
    }


def _mark_delivery_sent(delivery_id: UUID) -> None:
    from loyalty.models import BroadcastDelivery

    BroadcastDelivery.objects.filter(pk=delivery_id).update(
        status=BroadcastDelivery.Status.SENT,
        sent_at=timezone.now(),
        error="",
    )


def _mark_delivery_failed(delivery_id: UUID, error: str) -> None:
    from loyalty.models import BroadcastDelivery

    BroadcastDelivery.objects.filter(pk=delivery_id).update(
        status=BroadcastDelivery.Status.FAILED,
        error=redact_secrets(error)[:500],
    )


async def deliver_broadcast_async(
    broadcast_id: str,
    body: str,
    pending: list[PendingDelivery],
    *,
    rate_per_sec: float = BROADCAST_RATE_PER_SEC,
    concurrency: int = BROADCAST_CONCURRENCY,
) -> dict[str, Any]:
    """Send all pending deliveries concurrently under Telegram bulk limits."""
    token = (settings.TELEGRAM_BOT_TOKEN or "").strip()
    if not token:
        for item in pending:
            await asyncio.to_thread(_mark_delivery_failed, item.id, "no_token")
        progress = await asyncio.to_thread(
            _refresh_broadcast_progress, broadcast_id, status="done", failed_run=len(pending)
        )
        return {"broadcast_id": broadcast_id, "sent": 0, "failed": len(pending), **progress}

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    sem = asyncio.Semaphore(max(1, concurrency))
    limiter = AsyncRateLimiter(rate_per_sec)
    sent = 0
    failed = 0
    lock = asyncio.Lock()
    done_since_progress = 0

    await asyncio.to_thread(
        _refresh_broadcast_progress, broadcast_id, status="running", failed_run=0
    )

    async with httpx.AsyncClient(timeout=BROADCAST_HTTP_TIMEOUT) as client:

        async def one(item: PendingDelivery) -> None:
            nonlocal sent, failed, done_since_progress
            async with sem:
                await limiter.acquire()
                try:
                    await _post_send_message(client, url, item.telegram_id, body)
                    await asyncio.to_thread(_mark_delivery_sent, item.id)
                    async with lock:
                        sent += 1
                        done_since_progress += 1
                        need_progress = done_since_progress >= BROADCAST_PROGRESS_EVERY
                        if need_progress:
                            done_since_progress = 0
                    if need_progress:
                        await asyncio.to_thread(
                            _refresh_broadcast_progress,
                            broadcast_id,
                            status="running",
                            failed_run=failed,
                        )
                except Exception as exc:  # noqa: BLE001
                    safe_err = redact_secrets(str(exc))[:500]
                    await asyncio.to_thread(_mark_delivery_failed, item.id, safe_err)
                    logger.warning("broadcast delivery failed id=%s err=%s", item.id, safe_err)
                    async with lock:
                        failed += 1
                        done_since_progress += 1
                        need_progress = done_since_progress >= BROADCAST_PROGRESS_EVERY
                        if need_progress:
                            done_since_progress = 0
                    if need_progress:
                        await asyncio.to_thread(
                            _refresh_broadcast_progress,
                            broadcast_id,
                            status="running",
                            failed_run=failed,
                        )

        await asyncio.gather(*(one(item) for item in pending))

    progress = await asyncio.to_thread(
        _refresh_broadcast_progress, broadcast_id, status="done", failed_run=failed
    )
    return {"broadcast_id": broadcast_id, "sent": sent, "failed": failed, **progress}
