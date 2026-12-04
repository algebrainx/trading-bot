"""Live adapter tests. Everything uses a FAKE ccxt module: no network, no real exchange."""
import contextlib
import io
import json
import os
import tempfile
import unittest

from tests.helpers import close_logging, fake_secret, make_fake_ccxt, quiet_logging, T0
from tradingbot import cli, logs
from tradingbot.broker import BrokerError
from tradingbot.brokers.ccxt_broker import (CcxtBroker, ENV_ALLOW_MAINNET, ENV_KEY, ENV_SECRET, LiveGateError,
                                            check_gates)
from tradingbot.models import Order

PHRASE = "I accept losing every cent of this account"


class LiveBase(unittest.TestCase):
    def setUp(self):
        quiet_logging()
        self.addCleanup(close_logging)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.key = fake_secret("k")
        self.secret = fake_secret("s", 40)
        self.rec = {}
        self.ccxt = make_fake_ccxt(self.rec)
        self.cfg_path = os.path.join(self.tmp.name, "live.json")
        self.write_cfg()

    def write_cfg(self, enabled=True, phrase=PHRASE, **extra_live):
        live = {"enabled": enabled, "exchange": "fakex", "max_order_notional": 25.0, "confirm_phrase": phrase,
                "state_path": os.path.join(self.tmp.name, "live-state.json")}
        live.update(extra_live)
        cfg = {"general": {"symbol": "BTC/USDT", "log_dir": os.path.join(self.tmp.name, "logs")},
               "data": {"poll_seconds": 0.01}, "live": live,
               "risk": {"allowed_symbols": ["BTC/USDT"], "max_order_notional": 1000.0}}
        with open(self.cfg_path, "w") as fh:
            json.dump(cfg, fh)

    def env(self, **over):
        e = {ENV_KEY: self.key, ENV_SECRET: self.secret, ENV_ALLOW_MAINNET: "yes"}
        e.update(over)
        return {k: v for k, v in e.items() if v is not None}

    def run_cli(self, argv, env=None, typed=PHRASE, interactive=True):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stderr(err):
            code = cli.main(["live", "--config", self.cfg_path, "--max-bars", "3"] + argv,
                            env=self.env() if env is None else env, input_fn=lambda prompt: typed,
                            ccxt_module=self.ccxt, out=out, interactive=interactive)
        close_logging()
        return code, out.getvalue(), err.getvalue()


class GateTests(LiveBase):
    """Each missing gate => the bot refuses to start, and never even constructs an exchange."""

    def assertRefused(self, code, out, *needles):
        self.assertEqual(code, cli.EXIT_REFUSED, out)
        self.assertIn("REFUSING TO START", out)
        for n in needles:
            self.assertIn(n, out)
        self.assertEqual(self.rec["instances"], 0, "exchange must not be constructed when a gate is missing")
        self.assertEqual(self.rec["orders"], [])

    def test_mainnet_missing_live_flag_means_sandbox_not_mainnet(self):
        code, out, _ = self.run_cli(["--i-understand-the-risks"])
        self.assertEqual(code, 0, out)
        self.assertTrue(self.rec["sandbox"])  # sandbox mode was requested from the exchange
        self.assertIn("sandbox/testnet", out)

    def test_mainnet_missing_understand_flag(self):
        self.assertRefused(*self.run_cli(["--live"]), "--i-understand-the-risks is missing")

    def test_mainnet_missing_env_gate(self):
        for val in (None, "no", "YES", "true", ""):
            with self.subTest(val=val):
                self.assertRefused(*self.run_cli(["--live", "--i-understand-the-risks"],
                                                 env=self.env(**{ENV_ALLOW_MAINNET: val})),
                                   ENV_ALLOW_MAINNET + "=yes")

    def test_mainnet_missing_config_phrase(self):
        self.write_cfg(phrase="")
        self.assertRefused(*self.run_cli(["--live", "--i-understand-the-risks"]), "live.confirm_phrase is not set")

    def test_mainnet_wrong_typed_phrase(self):
        self.assertRefused(*self.run_cli(["--live", "--i-understand-the-risks"], typed="i accept"),
                           "confirmation phrase did not match")

    def test_mainnet_needs_interactive_terminal(self):
        self.assertRefused(*self.run_cli(["--live", "--i-understand-the-risks"], interactive=False),
                           "interactive terminal")

    def test_live_disabled_in_config(self):
        self.write_cfg(enabled=False)
        self.assertRefused(*self.run_cli([]), "live.enabled is false")

    def test_missing_api_keys(self):
        self.assertRefused(*self.run_cli([], env={}), "TRADINGBOT_API_KEY")
        self.assertRefused(*self.run_cli([], env=self.env(**{ENV_SECRET: None})), "TRADINGBOT_API_SECRET")

    def test_all_missing_gates_are_listed_at_once(self):
        with self.assertRaises(LiveGateError) as cm:
            check_gates(True, False, type("L", (), {"enabled": False, "confirm_phrase": ""})(), {}, None)
        self.assertGreaterEqual(len(cm.exception.problems), 5)

    def test_all_gates_pass_mainnet_uses_real_mode_flag(self):
        code, out, _ = self.run_cli(["--live", "--i-understand-the-risks"])
        self.assertEqual(code, 0, out)
        self.assertNotIn("sandbox", self.rec)  # set_sandbox_mode was never called -> mainnet endpoint
        self.assertIn("MAINNET", out)
        self.assertIn("EXPERIMENTAL", out)

    def test_sandbox_unsupported_exchange_refuses_in_sandbox_mode(self):
        self.ccxt = make_fake_ccxt(self.rec, sandbox_ok=False)
        code, out, err = self.run_cli([])
        self.assertEqual(code, cli.EXIT_ERROR)
        self.assertIn("no sandbox", err)
        self.assertEqual(self.rec["orders"], [])


class OrderTests(LiveBase):
    def test_sandbox_run_places_hard_capped_orders_with_client_order_ids(self):
        code, out, _ = self.run_cli([])
        self.assertEqual(code, 0, out)
        self.assertGreaterEqual(len(self.rec["orders"]), 1)
        for o in self.rec["orders"]:
            self.assertLessEqual(o["amount"] * o["price"], 25.0 * 1.0001)  # live.max_order_notional
            self.assertTrue(o["params"]["clientOrderId"].startswith("tb-BTC/USDT-"))
            self.assertEqual(o["type"], "market")
        ids = [o["params"]["clientOrderId"] for o in self.rec["orders"]]
        self.assertEqual(len(ids), len(set(ids)))

    def test_credentials_only_passed_from_env_to_exchange(self):
        self.run_cli([])
        cfg = [c for c in self.rec["configs"] if "apiKey" in c][0]
        self.assertEqual((cfg["apiKey"], cfg["secret"]), (self.key, self.secret))
        feed_cfg = [c for c in self.rec["configs"] if "apiKey" not in c]
        self.assertTrue(feed_cfg)  # the market-data feed gets none

    def test_broker_hard_cap_refuses_oversized_order(self):
        b = CcxtBroker("fakex", "BTC/USDT", self.env(), sandbox=True, max_order_notional=25.0, ccxt_module=self.ccxt)
        price = b._ex.fetch_ticker("BTC/USDT")["last"]
        with self.assertRaises(BrokerError) as cm:
            b.submit(Order("big", "BTC/USDT", "buy", 26.0 / price))
        self.assertIn("max_order_notional", str(cm.exception))
        self.assertEqual(self.rec["orders"], [])
        fill = b.submit(Order("ok", "BTC/USDT", "buy", 20.0 / price))
        self.assertEqual(fill.status, "filled")
        # exits are reduce-only and exempt from the cap so a position can always be closed
        b._pos.qty = 50.0 / price
        sell = b.submit(Order("exit", "BTC/USDT", "sell", 50.0 / price, reduce_only=True))
        self.assertEqual(sell.status, "filled")

    def test_duplicate_client_order_id_not_resent(self):
        b = CcxtBroker("fakex", "BTC/USDT", self.env(), sandbox=True, max_order_notional=25.0, ccxt_module=self.ccxt)
        price = b._ex.fetch_ticker("BTC/USDT")["last"]
        o = Order("same", "BTC/USDT", "buy", 10.0 / price)
        self.assertIsNotNone(b.submit(o))
        self.assertIsNone(b.submit(o))
        self.assertEqual(len(self.rec["orders"]), 1)
        b2 = CcxtBroker("fakex", "BTC/USDT", self.env(), sandbox=True, max_order_notional=25.0, ccxt_module=self.ccxt)
        b2.load_dict(b.to_dict())  # after a restart
        self.assertIsNone(b2.submit(o))
        self.assertEqual(len(self.rec["orders"]), 1)

    def test_no_shorting_and_only_tracked_position_sold(self):
        b = CcxtBroker("fakex", "BTC/USDT", self.env(), ccxt_module=self.ccxt)
        with self.assertRaises(BrokerError):
            b.submit(Order("s", "BTC/USDT", "sell", 1.0))
        with self.assertRaises(BrokerError):
            b.submit(Order("l", "BTC/USDT", "buy", 1.0, type="limit", limit_price=1.0))

    def test_missing_ccxt_is_clear(self):
        import builtins
        real = builtins.__import__

        def fake_import(name, *a, **k):
            if name == "ccxt":
                raise ImportError
            return real(name, *a, **k)

        builtins.__import__ = fake_import
        try:
            with self.assertRaises(BrokerError) as cm:
                CcxtBroker("binance", "BTC/USDT", self.env())
        finally:
            builtins.__import__ = real
        self.assertIn("ccxt is not installed", str(cm.exception))

    def test_state_file_never_contains_credentials(self):
        self.run_cli([])
        with open(os.path.join(self.tmp.name, "live-state.json")) as fh:
            text = fh.read()
        self.assertNotIn(self.key, text)
        self.assertNotIn(self.secret, text)

    def test_repr_masks_keys(self):
        b = CcxtBroker("fakex", "BTC/USDT", self.env(), ccxt_module=self.ccxt)
        self.assertNotIn(self.key, repr(b))
        self.assertIn("masked", repr(b))


if __name__ == "__main__":
    unittest.main()
