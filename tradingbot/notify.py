"""Optional notifications (webhook / Telegram) via urllib. Off by default.
Tokens and URLs come from environment variables only; failures never affect trading."""
from __future__ import annotations

import json
import urllib.parse
import urllib.request
from typing import Any, Dict, Mapping, Optional

from . import logs


class Notifier:
    def __init__(self, webhook_url: Optional[str] = None, telegram_token: Optional[str] = None,
                 telegram_chat_id: Optional[str] = None, telegram_api_base: str = "https://api.telegram.org",
                 timeout: float = 5.0):
        for u in (webhook_url, telegram_api_base):
            if u and urllib.parse.urlparse(u).scheme not in ("http", "https"):
                raise ValueError("notification URLs must be http(s)")
        self.webhook_url = webhook_url
        self.telegram_token = telegram_token
        self.telegram_chat_id = telegram_chat_id
        self.telegram_api_base = telegram_api_base.rstrip("/")
        self.timeout = timeout
        logs.REDACTOR.add(webhook_url, telegram_token)

    @property
    def active(self) -> bool:
        return bool(self.webhook_url or (self.telegram_token and self.telegram_chat_id))

    @classmethod
    def from_config(cls, cfg: Any, env: Optional[Mapping[str, str]] = None) -> Optional["Notifier"]:
        import os
        env = os.environ if env is None else env
        if not cfg.enabled:
            return None
        n = cls(env.get(cfg.webhook_url_env) or None, env.get(cfg.telegram_token_env) or None,
                env.get(cfg.telegram_chat_id_env) or None, cfg.telegram_api_base, cfg.timeout_seconds)
        return n if n.active else None

    def _post(self, url: str, payload: Dict[str, Any]) -> None:
        req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"),
                                     headers={"Content-Type": "application/json",
                                              "User-Agent": "tradingbot-notify"}, method="POST")
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:  # noqa: S310 (scheme checked above)
            resp.read()

    def send(self, text: str) -> bool:
        ok = True
        targets = []
        if self.webhook_url:
            targets.append((self.webhook_url, {"text": text, "content": text}))
        if self.telegram_token and self.telegram_chat_id:
            targets.append(("%s/bot%s/sendMessage" % (self.telegram_api_base, self.telegram_token),
                            {"chat_id": self.telegram_chat_id, "text": text}))
        for url, payload in targets:
            try:
                self._post(url, payload)
            except Exception as exc:  # never let a notification break the bot
                ok = False
                host = urllib.parse.urlparse(url).netloc
                logs.get_logger().warning("notification to %s failed: %s" % (host, type(exc).__name__),
                                          extra={"event": "notify_failed", "data": {}})
        return ok
