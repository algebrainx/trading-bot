import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

from tests.helpers import fake_secret, quiet_logging, close_logging
from tradingbot.config import validate
from tradingbot.notify import Notifier


class _Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        self.server.received.append((self.path, json.loads(self.rfile.read(n))))
        code = self.server.code
        self.send_response(code)
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, *a):
        pass


class NotifyTests(unittest.TestCase):
    def setUp(self):
        quiet_logging()
        self.addCleanup(close_logging)
        self.srv = HTTPServer(("127.0.0.1", 0), _Handler)
        self.srv.received, self.srv.code = [], 200
        self.base = "http://127.0.0.1:%d" % self.srv.server_port
        t = threading.Thread(target=self.srv.serve_forever, daemon=True)
        t.start()
        self.addCleanup(lambda: (self.srv.shutdown(), self.srv.server_close()))

    def test_off_by_default(self):
        self.assertIsNone(Notifier.from_config(validate({}).notify, {"TRADINGBOT_WEBHOOK_URL": self.base}))

    def test_enabled_but_no_env_means_inactive(self):
        self.assertIsNone(Notifier.from_config(validate({"notify": {"enabled": True}}).notify, {}))

    def test_webhook_delivery(self):
        cfg = validate({"notify": {"enabled": True}}).notify
        n = Notifier.from_config(cfg, {"TRADINGBOT_WEBHOOK_URL": self.base + "/hook"})
        self.assertTrue(n.send("kill switch tripped"))
        path, body = self.srv.received[0]
        self.assertEqual(path, "/hook")
        self.assertEqual(body["text"], "kill switch tripped")

    def test_telegram_delivery_uses_env_token(self):
        token = "123456:" + fake_secret("tg", 30)
        cfg = validate({"notify": {"enabled": True, "telegram_api_base": self.base}}).notify
        n = Notifier.from_config(cfg, {"TRADINGBOT_TELEGRAM_TOKEN": token, "TRADINGBOT_TELEGRAM_CHAT_ID": "42"})
        self.assertTrue(n.send("hello"))
        path, body = self.srv.received[0]
        self.assertEqual(path, "/bot%s/sendMessage" % token)
        self.assertEqual(body, {"chat_id": "42", "text": "hello"})

    def test_http_errors_and_dead_servers_never_raise(self):
        n = Notifier(webhook_url=self.base, timeout=1.0)
        self.srv.code = 500
        self.assertFalse(n.send("x"))
        dead = Notifier(webhook_url="http://127.0.0.1:1/", timeout=1.0)
        self.assertFalse(dead.send("x"))

    def test_only_http_schemes(self):
        with self.assertRaises(ValueError):
            Notifier(webhook_url="file:///etc/passwd")
        with self.assertRaises(ValueError):
            Notifier(webhook_url="ftp://example.com/x")

    def test_engine_notifies_on_kill_switch(self):
        from tests.helpers import AlwaysLong, ListFeed, bars_from_opens, make_engine
        from tradingbot.risk import RiskLimits
        bars = bars_from_opens([100.0] * 12 + [100 - 3 * i for i in range(1, 12)] + [60.0] * 30)
        lim = RiskLimits(max_position_fraction=1.0, max_order_notional=1e9, min_cash_buffer=0.0, stop_loss=0.0,
                         take_profit=0.0, daily_loss_limit=0.0, max_drawdown=0.2, allowed_symbols=["SYNTH/USD"])
        eng = make_engine(bars, AlwaysLong(), lim, notifier=Notifier(webhook_url=self.base))
        eng.run()
        texts = [b["text"] for _, b in self.srv.received]
        self.assertTrue(any("KILL SWITCH" in t for t in texts))
        self.assertTrue(any("started" in t for t in texts))


if __name__ == "__main__":
    unittest.main()
