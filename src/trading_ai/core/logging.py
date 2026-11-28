"""Structured logging with secret redaction."""

from __future__ import annotations

import json
import logging
import re
import sys
import time

_REDACT_PATTERNS = [
    re.compile(r"(Bearer\s+)[A-Za-z0-9._\-]+", re.IGNORECASE),
    re.compile(r"xai-[A-Za-z0-9]{8,}"),
    re.compile(r"gsk_[A-Za-z0-9]{8,}"),  # Groq
    re.compile(r"AIza[0-9A-Za-z_\-]{20,}"),  # Google / Gemini
    re.compile(r"([?&]key=)[0-9A-Za-z_\-]{16,}"),
    re.compile(r"([?&]apikey=)[^&\s\"']+", re.IGNORECASE),  # Alpha Vantage, NewsData.io (key in the URL)
    re.compile(r"(bot)\d{6,}:[A-Za-z0-9_\-]{20,}"),
    re.compile(r"(api/webhooks/)\S+"),
]


def redact(text: str) -> str:
    for pat in _REDACT_PATTERNS:
        text = pat.sub(lambda m: (m.group(1) if m.groups() else "") + "***REDACTED***", text)
    return text


class JsonFormatter(logging.Formatter):
    def __init__(self, service: str) -> None:
        super().__init__()
        self.service = service

    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(record.created)),
            "level": record.levelname,
            "service": self.service,
            "logger": record.name,
            "msg": redact(record.getMessage()),
        }
        if record.exc_info:
            payload["exc"] = redact(self.formatException(record.exc_info))
        return json.dumps(payload, default=str)


def setup_logging(level: str = "INFO", service: str = "trading_ai") -> None:
    root = logging.getLogger()
    root.handlers.clear()
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(JsonFormatter(service))
    root.addHandler(handler)
    root.setLevel(level.upper())
    for noisy in ("httpx", "httpcore", "sqlalchemy.engine", "aiosqlite", "uvicorn.access"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
