# -*- coding: utf-8 -*-
"""Redact Telegram bot tokens from logs and stored error strings."""

from __future__ import annotations

import re

from django.conf import settings

# https://api.telegram.org/bot123:AA…/sendMessage
_BOT_TOKEN_IN_URL = re.compile(r"/bot\d+:[A-Za-z0-9_-]+/", re.IGNORECASE)
# bare token shape: digits:secret
_BOT_TOKEN_BARE = re.compile(r"\b\d{6,}:[A-Za-z0-9_-]{20,}\b")


def redact_secrets(text: str | None) -> str:
    if not text:
        return ""
    out = str(text)
    out = _BOT_TOKEN_IN_URL.sub("/bot***:***/", out)
    out = _BOT_TOKEN_BARE.sub("***:***", out)
    token = (getattr(settings, "TELEGRAM_BOT_TOKEN", None) or "").strip()
    if token and token in out:
        out = out.replace(token, "***")
    return out
