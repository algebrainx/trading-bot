import math
import unittest

from tradingbot import indicators as ind


def naive_rsi(values, n):
    gains = [max(values[i] - values[i - 1], 0) for i in range(1, len(values))]
    losses = [max(values[i - 1] - values[i], 0) for i in range(1, len(values))]
    ag, al = sum(gains[:n]) / n, sum(losses[:n]) / n
    for g, l in zip(gains[n:], losses[n:]):
        ag, al = (ag * (n - 1) + g) / n, (al * (n - 1) + l) / n
    return 100.0 if al == 0 else 100 - 100 / (1 + ag / al)


class IndicatorTests(unittest.TestCase):
    def test_sma(self):
        self.assertEqual(ind.sma([1, 2, 3, 4, 5], 3), 4.0)
        self.assertIsNone(ind.sma([1, 2], 3))

    def test_sma_rejects_bad_period(self):
        with self.assertRaises(ValueError):
            ind.sma([1, 2, 3], 0)

    def test_ema_known_values(self):
        # seed = SMA(1,2,3)=2; k=0.5 -> 3 -> 3.5 for next values 4,5? (4*.5+2*.5=3; 5*.5+3*.5=4)
        self.assertEqual(ind.ema_series([1, 2, 3, 4, 5], 3), [2.0, 3.0, 4.0])
        self.assertEqual(ind.ema([1, 2, 3, 4, 5], 3), 4.0)
        self.assertIsNone(ind.ema([1], 3))

    def test_highest_lowest(self):
        v = [3, 9, 1, 4]
        self.assertEqual(ind.highest(v, 3), 9)
        self.assertEqual(ind.lowest(v, 3), 1)
        self.assertEqual(ind.highest(v, 2), 4)
        self.assertIsNone(ind.highest(v, 5))

    def test_stdev(self):
        self.assertAlmostEqual(ind.stdev([2, 4, 4, 4, 5, 5, 7, 9], 8), math.sqrt(32 / 7))
        self.assertIsNone(ind.stdev([1, 2], 3))

    def test_rsi_extremes(self):
        self.assertEqual(ind.rsi(list(range(1, 40)), 14), 100.0)
        self.assertEqual(ind.rsi(list(range(40, 1, -1)), 14), 0.0)
        self.assertEqual(ind.rsi([5.0] * 40, 14), 50.0)
        self.assertIsNone(ind.rsi([1, 2, 3], 14))

    def test_rsi_matches_independent_wilder_implementation(self):
        vals = [100 + 5 * math.sin(i / 3.0) + (i % 7) * 0.3 for i in range(60)]
        window = vals[-(ind.RSI_WINDOW_FACTOR * 14 + 1):]
        self.assertAlmostEqual(ind.rsi(vals, 14), naive_rsi(window, 14), places=9)

    def test_rsi_bounded(self):
        import random
        rng = random.Random(1)
        v = [100.0]
        for _ in range(300):
            v.append(max(1.0, v[-1] + rng.gauss(0, 2)))
            r = ind.rsi(v, 14)
            if r is not None:
                self.assertTrue(0.0 <= r <= 100.0)


if __name__ == "__main__":
    unittest.main()
