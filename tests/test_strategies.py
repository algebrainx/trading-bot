import unittest

from tests.helpers import bars_from_opens
from tradingbot.models import Signal
from tradingbot.strategies import StrategyContext, StrategyError, available, create


def ctx_for(closes, qty=0.0, entry=0.0, equity=10000.0, highs=None, lows=None):
    bars = bars_from_opens(closes)
    return StrategyContext("S", bars, closes, highs or [b.high for b in bars], lows or [b.low for b in bars],
                           bars[-1].ts, closes[-1], qty, entry, equity, equity - qty * closes[-1], 0.25)


class StrategyTests(unittest.TestCase):
    def test_registry(self):
        self.assertEqual(set(available()), {"sma_cross", "rsi_reversion", "donchian_breakout", "grid_dca"})

    def test_unknown_strategy_and_params(self):
        with self.assertRaises(StrategyError):
            create("nope")
        with self.assertRaises(StrategyError) as cm:
            create("sma_cross", {"fats": 3})
        self.assertIn("unknown parameter", str(cm.exception))
        for params in ({"fast": 30, "slow": 10}, {"fast": "a"}, {"fast": 2.5}, {"short": 1}):
            with self.assertRaises(StrategyError):
                create("sma_cross", params)

    def test_sma_cross(self):
        s = create("sma_cross", {"fast": 2, "slow": 4})
        self.assertEqual(s.on_bar(ctx_for([1, 2, 3])).action, "HOLD")  # warming up
        up = s.on_bar(ctx_for([1, 2, 3, 4, 5, 6]))
        self.assertEqual((up.action, up.target), ("BUY", 1.0))
        down = s.on_bar(ctx_for([6, 5, 4, 3, 2, 1]))
        self.assertEqual(down.action, "FLAT")
        short = create("sma_cross", {"fast": 2, "slow": 4, "short": True})
        self.assertEqual(short.on_bar(ctx_for([6, 5, 4, 3, 2, 1])).target, -1.0)

    def test_rsi_reversion(self):
        s = create("rsi_reversion", {"period": 5})
        self.assertEqual(s.on_bar(ctx_for([100, 99, 98, 97, 96, 95, 94, 93])).action, "BUY")
        self.assertEqual(s.on_bar(ctx_for([93, 94, 95, 96, 97, 98, 99, 100])).action, "FLAT")
        self.assertEqual(s.on_bar(ctx_for([100, 100.5, 100, 100.5, 100, 100.5, 100])).action, "HOLD")

    def test_donchian_uses_only_prior_bars(self):
        s = create("donchian_breakout", {"entry": 5, "exit": 3})
        closes = [10, 11, 10, 11, 10, 11, 20]
        c = ctx_for(closes)
        self.assertEqual(s.on_bar(c).action, "BUY")
        # a bar that merely equals its own high is not a breakout of the PRIOR high
        closes2 = [10, 11, 10, 11, 10, 11, 11]
        self.assertNotEqual(s.on_bar(ctx_for(closes2)).action, "BUY")
        self.assertEqual(s.on_bar(ctx_for([10, 11, 10, 11, 10, 11, 1])).action, "FLAT")

    def test_grid_dca_scales_in_and_out(self):
        s = create("grid_dca", {"grid_pct": 0.05, "step": 0.2})
        self.assertEqual(s.on_bar(ctx_for([100])).target, 0.2)
        # holding 5 units (500 = 20% of the 2500 cap = 0.2 fraction), price fell 6% -> add a step
        d = s.on_bar(ctx_for([100, 94], qty=5, entry=100))
        self.assertAlmostEqual(d.target, 0.188 + 0.2, places=3)
        u = s.on_bar(ctx_for([100, 106], qty=5, entry=100))
        self.assertAlmostEqual(u.target, 0.212 - 0.2, places=3)
        self.assertEqual(s.on_bar(ctx_for([100, 101], qty=5, entry=100)).action, "HOLD")

    def test_signals_always_valid(self):
        import random
        rng = random.Random(0)
        closes = [100.0]
        for _ in range(400):
            closes.append(max(1.0, closes[-1] * (1 + rng.gauss(0, 0.03))))
        for name in available():
            s = create(name)
            for i in range(1, len(closes), 7):
                sig = s.on_bar(ctx_for(closes[:i], qty=rng.choice([0, 3]), entry=closes[i - 1]))
                self.assertIsInstance(sig, Signal)


if __name__ == "__main__":
    unittest.main()
