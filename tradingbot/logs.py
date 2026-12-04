"""Logging: JSON-lines file + human console, with secret redaction on both."""
from __future__ import annotations

import json
import logging
import os
import re
import sys
import time
from typing import Any, Iterable, Optional, Set

LOGGER_NAME = "tradingbot"

_SECRET_ENV_HINTS = ("KEY", "SECRET", "TOKEN", "PASSWORD", "PASSPHRASE", "WEBHOOK")
_KV_RE = re.compile(
    r"(?i)(api[_-]?key|api[_-]?secret|secret|token|passphrase|password)([\"']?\s*[:=]\s*[\"']?)([^\s\"',}&]+)"
)
_TELEGRAM_RE = re.compile(r"bot\d{5,}:[A-Za-z0-9_-]{10,}")


def mask_secret(value: Optional[str]) -> str:
    """Never reveals any characters, only whether and how long a secret is."""
    if not value:
        return "<not set>"
    return "***(len=%d)" % len(value)


class Redactor:
    def __init__(self) -> None:
        self._secrets: Set[str] = set()

    def add(self, *values: Optional[str]) -> None:
        for v in values:
            if v and len(v) >= 4:
                self._secrets.add(v)

    def add_from_env(self, env: Optional[Any] = None) -> None:
        env = os.environ if env is None else env
        for name, value in env.items():
            if value and len(value) >= 6 and any(h in name.upper() for h in _SECRET_ENV_HINTS):
                self.add(value)

    def clear(self) -> None:
        self._secrets.clear()

    def redact(self, text: str) -> str:
        for s in sorted(self._secrets, key=len, reverse=True):
            text = text.replace(s, "***")
        text = _TELEGRAM_RE.sub("bot***", text)
        return _KV_RE.sub(lambda m: m.group(1) + m.group(2) + "***", text)


REDACTOR = Redactor()


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        row = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(record.created)) + "Z",
            "level": record.levelname,
            "event": getattr(record, "event", "log"),
            "msg": record.getMessage(),
        }
        data = getattr(record, "data", None)
        if data:
            row["data"] = data
        return REDACTOR.redact(json.dumps(row, default=str, sort_keys=False))


class ConsoleFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        stamp = time.strftime("%H:%M:%S", time.gmtime(record.created))
        return REDACTOR.redact("%s %-7s %s" % (stamp, record.levelname, record.getMessage()))


def setup_logging(log_dir: Optional[str], verbose: bool = True, console: bool = True,
                  stream: Any = None) -> logging.Logger:
    logger = logging.getLogger(LOGGER_NAME)
    for h in list(logger.handlers):
        logger.removeHandler(h)
        try:
            h.close()
        except Exception:
            pass
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    REDACTOR.add_from_env()
    if log_dir:
        os.makedirs(log_dir, exist_ok=True)
        fh = logging.FileHandler(os.path.join(log_dir, "tradingbot.jsonl"), encoding="utf-8")
        fh.setFormatter(JsonFormatter())
        fh.setLevel(logging.DEBUG)
        logger.addHandler(fh)
    if console:
        ch = logging.StreamHandler(stream or sys.stderr)
        ch.setFormatter(ConsoleFormatter())
        ch.setLevel(logging.INFO if verbose else logging.WARNING)
        logger.addHandler(ch)
    if not logger.handlers:
        logger.addHandler(logging.NullHandler())
    return logger


def get_logger() -> logging.Logger:
    return logging.getLogger(LOGGER_NAME)


def event(level: int, name: str, msg: str, **data: Any) -> None:
    get_logger().log(level, msg, extra={"event": name, "data": data})
