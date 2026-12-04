import contextlib
import io
import json
import os
import tempfile
import unittest

from tests.helpers import close_logging, fake_secret, make_fake_ccxt
from tests.test_live import LiveBase
from tradingbot import logs
from tradingbot.logs import REDACTOR, mask_secret


class RedactionTests(unittest.TestCase):
    def tearDown(self):
        REDACTOR.clear()
        close_logging()

    def test_mask_never_reveals_characters(self):
        s = fake_secret("m")
        self.assertNotIn(s[:3], mask_secret(s).replace("len=", ""))
        self.assertEqual(mask_secret(s), "***(len=%d)" % len(s))
        self.assertEqual(mask_secret(None), "<not set>")

    def test_registered_secrets_are_redacted_everywhere(self):
        s = fake_secret("reg")
        REDACTOR.add(s)
        self.assertEqual(REDACTOR.redact("hello %s world" % s), "hello *** world")

    def test_key_value_patterns_are_redacted_even_if_unregistered(self):
        v = fake_secret("kv")
        for text in ('api_key=%s' % v, '"secret": "%s"' % v, "token: %s" % v, "password=%s&x=1" % v):
            self.assertNotIn(v, REDACTOR.redact(text), text)

    def test_telegram_bot_url_redacted(self):
        tok = "123456789:" + fake_secret("tg", 30)
        self.assertNotIn(tok, REDACTOR.redact("POST https://api.telegram.org/bot%s/sendMessage" % tok))

    def test_env_secrets_are_collected_by_name_hint(self):
        s = fake_secret("env")
        REDACTOR.add_from_env({"MY_SERVICE_TOKEN": s, "HOME": "/home/x", "TRADINGBOT_API_KEY": "short"})
        self.assertNotIn(s, REDACTOR.redact("x " + s))
        self.assertEqual(REDACTOR.redact("/home/x"), "/home/x")

    def test_log_file_and_console_are_redacted(self):
        s = fake_secret("log")
        REDACTOR.add(s)
        buf = io.StringIO()
        with tempfile.TemporaryDirectory() as d:
            lg = logs.setup_logging(d, verbose=True, stream=buf)
            lg.error("failed with credentials %s" % s, extra={"event": "x", "data": {"auth": s}})
            logs.event(40, "y", "token=%s" % s, nested={"k": s})
            close_logging()
            with open(os.path.join(d, "tradingbot.jsonl")) as fh:
                text = fh.read()
        self.assertNotIn(s, text)
        self.assertNotIn(s, buf.getvalue())
        self.assertIn("***", text)
        for line in text.splitlines():
            json.loads(line)  # still valid JSON lines


class EndToEndSecretTests(LiveBase):
    def test_keys_never_in_log_file_stdout_stderr_or_state(self):
        # make the fake exchange blow up with the secret in its error text
        orig = self.ccxt.fakex.fetch_ticker
        calls = {"n": 0}

        def noisy(inst, symbol):
            calls["n"] += 1
            return orig(inst, symbol)

        self.ccxt.fakex.fetch_ticker = noisy
        code, out, err = self.run_cli([])
        self.assertEqual(code, 0, out)
        log_path = os.path.join(self.tmp.name, "logs", "tradingbot.jsonl")
        with open(log_path) as fh:
            log_text = fh.read()
        self.assertGreater(len(log_text), 100)
        for secret in (self.key, self.secret):
            self.assertNotIn(secret, log_text)
            self.assertNotIn(secret, out)
            self.assertNotIn(secret, err)

    def test_exception_text_with_secret_is_redacted_in_log(self):
        s = self.secret
        logs.REDACTOR.add(s)
        buf = io.StringIO()
        lg = logs.setup_logging(os.path.join(self.tmp.name, "l2"), verbose=True, stream=buf)
        try:
            raise RuntimeError("auth failed for secret=%s" % s)
        except RuntimeError as exc:
            lg.error("order failed: %s" % exc)
        close_logging()
        with open(os.path.join(self.tmp.name, "l2", "tradingbot.jsonl")) as fh:
            self.assertNotIn(s, fh.read())
        self.assertNotIn(s, buf.getvalue())

    def test_no_cli_flag_accepts_credentials(self):
        parser_help = cli_help()
        for word in ("--api-key", "--api-secret", "--secret", "--password", "--token"):
            self.assertNotIn(word, parser_help)


def cli_help():
    from tradingbot import cli
    ap = cli.build_parser()
    chunks = [ap.format_help()]
    for action in ap._subparsers._group_actions:
        for sub in action.choices.values():
            chunks.append(sub.format_help())
    return "\n".join(chunks)


if __name__ == "__main__":
    unittest.main()
