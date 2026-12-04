"""ATR-based sizing and trailing stop: hand-computed values, limits still veto, persistence, no lookahead."""
import contextlib
import io
import json
import os
import tempfile
import unittest

from tests.helpers import HOUR, T0, close_logging, make_engine, quiet_logging
from tests.test_risk import SYM, pf, rm, rules
from tradingbot import cli
from tradingbot import indicators as ind
from tradingbot.config import ConfigError, validate
from tradingbot.feeds import SyntheticFeed
from tradingbot.models import Portfolio, Signal
from tradingbot.risk import RiskLimits
from tradingbot.strategies import create


def atr_pf(atr=2.0, **kw):
    p = pf(**kw)
    if atr is not None:
        p.extras["atr"] = atr
    return p


def atr_rm(**kw):
    kw.setdefault("sizing_mode", "atr")
    kw.setdefault("max_position_fraction", 0.5)
    kw.setdefault("max_order_notional", 1e9)
    kw.setdefault("stop_loss", 0.0)
    kw.setdefault("take_profit", 0.0)
    return rm(**kw)


class AtrIndicatorTests(unittest.TestCase):
    def test_atr_hand_computed(self):
        highs = [10, 11, 13, 15]
        lows = [8, 9, 10, 14]
        closes = [9, 10, 12, 14.5]
        # TR1 = max(2, |11-9|, |9-9|) = 2; TR2 = max(3, |13-10|, |10-10|) = 3
        self.assertAlmostEqual(ind.atr(highs[:3], lows[:3], closes[:3], 2), 2.5)
        # TR3 (gap up) = max(1, |15-12|, |14-12|) = 3 -> (2.5 * 1 + 3) / 2 = 2.75
        self.assertAlmostEqual(ind.atr(highs, lows, closes, 2), 2.75)

    def test_atr_needs_n_plus_one_bars_and_validates(self):
        self.assertIsNone(ind.atr([2, 3], [1, 2], [1.5, 2.5], 2))
        with self.assertRaises(ValueError):
            ind.atr([1, 2], [1], [1, 2], 1)
        with self.assertRaises(ValueError):
            ind.atr([1, 2], [1, 2], [1, 2], 0)

    def test_atr_independent_of_history_length(self):
        import math
        closes = [100 + 5 * math.sin(i / 4.0) + i * 0.05 for i in range(1500)]
        highs = [c + 1 + (i % 3) * 0.2 for i, c in enumerate(closes)]
        lows = [c - 1 - (i % 5) * 0.1 for i, c in enumerate(closes)]
        full = ind.atr(highs, lows, closes, 14)
        tail = ind.atr(highs[-200:], lows[-200:], closes[-200:], 14)
        self.assertEqual(full, tail)


class AtrSizingTests(unittest.TestCase):
    def test_size_risks_fixed_fraction_of_equity(self):
        # 1 % of 10000 = 100 at risk; stop distance 2 x ATR 2 = 4 -> 25 units (2500 notional)
        d = atr_rm(risk_per_trade=0.01, atr_stop_mult=2.0).review(Signal.buy(), atr_pf(atr=2.0))
        self.assertEqual(len(d.orders), 1)
        self.assertAlmostEqual(d.orders[0].qty, 25.0)
        self.assertAlmostEqual(d.orders[0].qty * 2.0 * 2.0, 100.0)  # loss if the ATR stop is hit
        self.assertTrue(any("atr sizing" in n for n in d.notes))

    def test_bigger_atr_means_smaller_position(self):
        small = atr_rm().review(Signal.buy(), atr_pf(atr=1.0)).orders[0].qty
        large = atr_rm().review(Signal.buy(), atr_pf(atr=3.0)).orders[0].qty
        self.assertAlmostEqual(small / large, 3.0)

    def test_conviction_scales_the_risk_based_size(self):
        d = atr_rm().review(Signal(0.5), atr_pf(atr=2.0))
        self.assertAlmostEqual(d.orders[0].qty, 12.5)

    def test_max_position_fraction_still_caps(self):
        # risk-based size would be 100 units; the cap is 0.5 * 10000 / 100 = 50 units
        d = atr_rm().review(Signal.buy(), atr_pf(atr=0.5))
        self.assertAlmostEqual(d.orders[0].qty, 50.0)

    def test_max_order_notional_still_resizes(self):
        d = atr_rm(max_order_notional=1000.0).review(Signal.buy(), atr_pf(atr=2.0))
        self.assertAlmostEqual(d.orders[0].qty * 100, 1000.0)
        self.assertTrue(any("max_order_notional" in n for n in d.notes))

    def test_min_cash_buffer_still_vetoes(self):
        d = atr_rm().review(Signal.buy(), atr_pf(atr=0.5, cash=900.0, equity=10000.0, qty=20, entry=100))
        self.assertEqual(d.orders, [])
        self.assertIn("min_cash_buffer", rules(d))

    def test_kill_switch_still_vetoes_and_flattens(self):
        r = atr_rm(max_drawdown=0.1)
        r.observe(T0, 10000)
        r.observe(T0 + HOUR, 8500)
        d = r.review(Signal.buy(), atr_pf(ts=T0 + HOUR, qty=10, entry=100))
        self.assertEqual(rules(d), ["kill_switch"])
        self.assertEqual([o.side for o in d.orders], ["sell"])

    def test_allowlist_still_vetoes(self):
        d = atr_rm().review(Signal.buy(), atr_pf(symbol="OTHER/USD"))
        self.assertEqual(rules(d), ["symbol_allowlist"])

    def test_rate_limit_still_vetoes(self):
        r = atr_rm(max_orders_per_minute=1)
        self.assertEqual(len(r.review(Signal.buy(), atr_pf()).orders), 1)
        d = r.review(Signal.buy(), atr_pf(ts=T0 + 5))
        self.assertEqual(d.orders, [])
        self.assertEqual(rules(d), ["max_orders_per_minute"])

    def test_no_atr_vetoes_entries_but_never_exits(self):
        r = atr_rm()
        d = r.review(Signal.buy(), atr_pf(atr=None))
        self.assertEqual((d.orders, rules(d)), ([], ["atr_unavailable"]))
        d = r.review(Signal.flat(), atr_pf(atr=None, qty=10, entry=100, cash=9000))
        self.assertEqual([(o.side, o.qty) for o in d.orders], [("sell", 10)])
        d = atr_rm().review(Signal.buy(), atr_pf(atr=0.0))
        self.assertEqual(rules(d), ["atr_unavailable"])

    def test_fraction_mode_ignores_atr(self):
        r = rm(max_position_fraction=0.25, max_order_notional=1e9)
        d = r.review(Signal.buy(), atr_pf(atr=0.01))
        self.assertAlmostEqual(d.orders[0].qty * 100, 2500.0)


class AtrStopTests(unittest.TestCase):
    def test_atr_stop_exit_in_atr_mode(self):
        r = atr_rm(atr_stop_mult=2.0)
        held = dict(qty=10, entry=100, cash=9000, equity=10000)
        self.assertEqual(r.review(None, atr_pf(atr=2.0, price=100, **held)).orders, [])  # records entry ATR 2
        self.assertAlmostEqual(r.entry_atr, 2.0)
        self.assertEqual(r.review(None, atr_pf(atr=5.0, price=96.5, **held)).orders, [])  # later ATR is irrelevant
        d = r.review(None, atr_pf(atr=5.0, price=96.0, **held))  # entry 100 - 2 x 2 = 96
        self.assertEqual(len(d.orders), 1)
        self.assertIn("ATR stop", d.orders[0].reason)

    def test_atr_stop_not_active_in_fraction_mode(self):
        r = rm(stop_loss=0.0, take_profit=0.0)
        held = dict(qty=10, entry=100, cash=9000, equity=10000)
        r.review(None, atr_pf(atr=2.0, price=100, **held))
        self.assertEqual(r.review(None, atr_pf(atr=2.0, price=90, **held)).orders, [])


class TrailingStopTests(unittest.TestCase):
    def held(self, price, **kw):
        return pf(ts=T0, price=price, qty=10, entry=100, cash=9000, **kw)

    def test_trailing_stop_follows_best_close(self):
        r = rm(trailing_stop=0.05, stop_loss=0.0, take_profit=0.0)
        for px in (110, 120, 115):  # level after 120 is 114
            self.assertEqual(r.review(None, self.held(px)).orders, [], px)
        d = r.review(None, self.held(113.9))
        self.assertEqual([(o.side, o.qty, o.reduce_only) for o in d.orders], [("sell", 10, True)])
        self.assertIn("trailing-stop", d.orders[0].reason)

    def test_trailing_stop_never_moves_down(self):
        r = rm(trailing_stop=0.05, stop_loss=0.0, take_profit=0.0)
        r.review(None, self.held(120))
        r.review(None, self.held(116))      # lower close does not lower the level
        self.assertAlmostEqual(r.extreme_price, 120.0)
        self.assertEqual(len(r.review(None, self.held(113.0)).orders), 1)

    def test_trailing_stop_for_short(self):
        r = rm(trailing_stop=0.05, allow_short=True, stop_loss=0.0, take_profit=0.0)
        short = lambda px: pf(price=px, qty=-10, entry=100, cash=11000)  # noqa: E731
        for px in (90, 80, 83.9):  # level after 80 is 84
            self.assertEqual(r.review(None, short(px)).orders, [], px)
        d = r.review(None, short(84.1))
        self.assertEqual(d.orders[0].side, "buy")

    def test_trailing_atr_multiple(self):
        r = rm(trailing_atr_mult=2.0, stop_loss=0.0, take_profit=0.0)
        r.review(None, atr_pf(atr=1.0, price=120, qty=10, entry=100, cash=9000))
        self.assertEqual(r.review(None, atr_pf(atr=1.0, price=118.5, qty=10, entry=100, cash=9000)).orders, [])
        d = r.review(None, atr_pf(atr=1.0, price=117.9, qty=10, entry=100, cash=9000))  # 120 - 2 x 1 = 118
        self.assertIn("x ATR", d.orders[0].reason)

    def test_off_by_default(self):
        r = rm(stop_loss=0.0, take_profit=0.0)
        r.review(None, self.held(150))
        self.assertEqual(r.review(None, self.held(60)).orders, [])

    def test_flat_resets_tracking(self):
        r = rm(trailing_stop=0.05, stop_loss=0.0, take_profit=0.0)
        r.review(None, self.held(150))
        r.review(None, pf(price=140))  # flat
        self.assertEqual((r.extreme_price, r.track_side), (0.0, 0))
        # a new position starts a fresh high-water mark (not 150)
        self.assertEqual(r.review(None, self.held(120)).orders, [])
        self.assertAlmostEqual(r.extreme_price, 120.0)

    def test_state_survives_restart(self):
        r = rm(trailing_stop=0.05, stop_loss=0.0, take_profit=0.0)
        r.review(None, self.held(120))
        saved = json.loads(json.dumps(r.to_dict()))
        restarted = rm(trailing_stop=0.05, stop_loss=0.0, take_profit=0.0)
        restarted.load_dict(saved)
        self.assertEqual(len(restarted.review(None, self.held(113.9)).orders), 1)
        fresh = rm(trailing_stop=0.05, stop_loss=0.0, take_profit=0.0)  # without state the mark would be lost
        self.assertEqual(fresh.review(None, self.held(113.9)).orders, [])

    def test_old_state_files_without_new_fields_load(self):
        r = rm()
        old = r.to_dict()
        for k in ("extreme_price", "entry_atr", "track_side"):
            del old[k]
        r2 = rm()
        r2.load_dict(old)
        self.assertEqual((r2.extreme_price, r2.entry_atr, r2.track_side), (0.0, 0.0, 0))

    def test_exit_is_not_blocked_by_rate_limit_or_allowlist(self):
        r = rm(trailing_stop=0.05, stop_loss=0.0, take_profit=0.0, max_orders_per_minute=1,
               allowed_symbols=["OTHER/USD"])
        r._count_order(T0)
        r.review(None, self.held(120))
        self.assertEqual(len(r.review(None, self.held(110)).orders), 1)


class AtrConfigTests(unittest.TestCase):
    def test_defaults_keep_plain_behaviour(self):
        c = validate({})
        self.assertEqual((c.risk.sizing_mode, c.risk.trailing_stop, c.risk.trailing_atr_mult), ("fraction", 0.0, 0.0))
        self.assertEqual(c.risk_limits(), RiskLimits(allowed_symbols=[c.general.symbol]))

    def test_valid_atr_config(self):
        c = validate({"risk": {"sizing_mode": "atr", "risk_per_trade": 0.005, "atr_period": 10,
                               "atr_stop_mult": 3.0, "trailing_stop": 0.04, "trailing_atr_mult": 2.5}})
        self.assertEqual(c.risk_limits().atr_period, 10)

    def test_invalid_values(self):
        cases = [({"sizing_mode": "kelly"}, "risk.sizing_mode must be one of"),
                 ({"risk_per_trade": 0.0}, "risk.risk_per_trade must be in (0, 1]"),
                 ({"risk_per_trade": 2}, "risk.risk_per_trade"),
                 ({"atr_period": 0}, "risk.atr_period must be >= 1"),
                 ({"atr_period": 2.5}, "risk.atr_period must be an integer"),
                 ({"atr_stop_mult": 0}, "risk.atr_stop_mult must be > 0"),
                 ({"trailing_stop": 1.5}, "risk.trailing_stop must be in [0, 1]"),
                 ({"trailing_atr_mult": -1}, "risk.trailing_atr_mult must be >= 0"),
                 ({"trailing_stop": "5%"}, "risk.trailing_stop must be a finite number")]
        for risk, needle in cases:
            with self.subTest(risk):
                with self.assertRaises(ConfigError) as cm:
                    validate({"risk": risk})
                self.assertIn(needle, str(cm.exception))

    def test_risk_per_trade_must_fit_inside_loss_limits(self):
        with self.assertRaises(ConfigError) as cm:
            validate({"risk": {"sizing_mode": "atr", "risk_per_trade": 0.05, "daily_loss_limit": 0.03}})
        self.assertIn("risk_per_trade must not exceed risk.daily_loss_limit", str(cm.exception))
        with self.assertRaises(ConfigError):
            validate({"risk": {"sizing_mode": "atr", "risk_per_trade": 0.2, "daily_loss_limit": 0, "max_drawdown": 0.1}})
        validate({"risk": {"sizing_mode": "fraction", "risk_per_trade": 0.05}})  # only checked in atr mode


class AtrEngineTests(unittest.TestCase):
    def setUp(self):
        quiet_logging()
        self.addCleanup(close_logging)

    def limits(self, **kw):
        base = dict(sizing_mode="atr", risk_per_trade=0.01, trailing_stop=0.04, trailing_atr_mult=3.0,
                    max_order_notional=1e9, allowed_symbols=["SYNTH/USD"])
        base.update(kw)
        return RiskLimits(**base)

    def test_runs_and_never_exceeds_position_cap(self):
        data = SyntheticFeed(seed=11, n_bars=700).generate()
        eng = make_engine(data, create("sma_cross", {"fast": 5, "slow": 20}), limits=self.limits())
        res = eng.run()
        self.assertGreater(len(res.trades), 2)
        for row in res.equity_rows:
            # target cap 25 %; price drift between rebalances is allowed
            self.assertLessEqual(row["position_qty"] * row["close"], 0.25 * row["equity"] * 1.3)

    def test_future_data_cannot_change_past_decisions(self):
        data = SyntheticFeed(seed=5, n_bars=500).generate()

        def trades(n):
            e = make_engine(data[:n], create("sma_cross", {"fast": 5, "slow": 20}), limits=self.limits())
            return e.run().trades

        short, full = trades(300), trades(500)
        self.assertGreater(len(short), 2)
        self.assertEqual(full[:len(short)], short)

    def test_engine_passes_atr_from_closed_bars(self):
        seen = []
        data = SyntheticFeed(seed=3, n_bars=120).generate()
        eng = make_engine(data, create("sma_cross", {"fast": 5, "slow": 20}), limits=self.limits())
        orig = eng.risk.review

        def spy(signal, p):
            seen.append((p.ts, p.extras.get("atr")))
            return orig(signal, p)

        eng.risk.review = spy
        eng.run()
        by_ts = {b.ts: i for i, b in enumerate(data)}
        for ts, atr in seen:
            i = by_ts[ts]
            expect = ind.atr([b.high for b in data[:i + 1]], [b.low for b in data[:i + 1]],
                             [b.close for b in data[:i + 1]], 14)
            self.assertEqual(atr, expect)

    def test_trailing_state_persists_across_a_restart(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "s.json")
            data = SyntheticFeed(seed=9, n_bars=400).generate()
            full = make_engine(data, create("sma_cross", {"fast": 5, "slow": 20}), limits=self.limits()).run().trades
            first = make_engine(data[:200], create("sma_cross", {"fast": 5, "slow": 20}), limits=self.limits(),
                                state_path=path)
            first.run()
            second = make_engine(data, create("sma_cross", {"fast": 5, "slow": 20}), limits=self.limits(),
                                 state_path=path)
            second.run()
            self.assertEqual(first.trades + second.trades, full)


class AtrCliTests(unittest.TestCase):
    def test_cli_flags(self):
        with tempfile.TemporaryDirectory() as d:
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stderr(err):
                code = cli.main(["backtest", "--quiet", "--bars", "400", "--sizing-mode", "atr",
                                 "--risk-per-trade", "0.005", "--trailing-stop", "0.04",
                                 "--out", os.path.join(d, "o")], env={}, out=out)
            close_logging()
            self.assertEqual(code, 0, err.getvalue())
            with contextlib.redirect_stderr(err):
                code = cli.main(["backtest", "--quiet", "--sizing-mode", "atr", "--risk-per-trade", "0.5",
                                 "--out", os.path.join(d, "o2")], env={}, out=io.StringIO())
            close_logging()
            self.assertEqual(code, 1)
            self.assertIn("risk_per_trade", err.getvalue())


if __name__ == "__main__":
    unittest.main()
