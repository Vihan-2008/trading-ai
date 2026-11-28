"""Optional outbound alerts (Discord/Slack-style webhook and/or Telegram). Never raises."""

from __future__ import annotations

import logging
import time

import httpx

from trading_ai.core.settings import Settings

log = logging.getLogger(__name__)
_last_sent: dict[str, float] = {}
MIN_INTERVAL = 600  # seconds between identical alerts


async def send_alert(settings: Settings, key: str, text: str, force: bool = False) -> bool:
    now = time.monotonic()
    if not force and now - _last_sent.get(key, -1e9) < MIN_INTERVAL:
        return False
    _last_sent[key] = now
    msg = f"[Trading AI · PAPER] {text}"[:1900]
    sent = False
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            if settings.alert_webhook_url:
                r = await client.post(
                    settings.alert_webhook_url.get_secret_value(),
                    json={"content": msg, "text": msg},
                )
                sent = r.is_success or sent
            if settings.telegram_bot_token and settings.telegram_chat_id:
                token = settings.telegram_bot_token.get_secret_value()
                r = await client.post(
                    f"https://api.telegram.org/bot{token}/sendMessage",
                    json={"chat_id": settings.telegram_chat_id, "text": msg},
                )
                sent = r.is_success or sent
    except Exception as e:
        log.warning("alert delivery failed: %s", type(e).__name__)
    return sent
