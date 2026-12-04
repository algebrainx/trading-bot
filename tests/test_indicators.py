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

    def test_bollinger_hand_computed(self):
        # window 2,4,4,4,5,5,7,9: mean 5, population variance 4 -> sd 2
        mid, up, lo = ind.bollinger([2, 4, 4, 4, 5, 5, 7, 9], 8, 2.0)
        self.assertEqual((mid, up, lo), (5.0, 9.0, 1.0))
        # only the last n values count
        self.assertEqual(ind.bollinger([100, 2, 4, 4, 4, 5, 5, 7, 9], 8, 1.0), (5.0, 7.0, 3.0))
        self.assertEqual(ind.bollinger([3.0] * 5, 5, 2.0), (3.0, 3.0, 3.0))
        self.assertIsNone(ind.bollinger([1, 2], 3))
        for n, k in ((1, 2.0), (3, 0.0), (0, 2.0)):
            with self.assertRaises(ValueError):
                ind.bollinger([1, 2, 3, 4], n, k)

    def test_macd_hand_computed(self):
        # fast=2 (k=2/3), slow=3 (k=1/2), signal=2 (k=2/3) on 1,2,4,7,11
        # EMA2 seeds 1.5 at idx1: 4->3.1667 (idx2), 7->5.7222 (idx3), 11->9.2407 (idx4)
        # EMA3 seeds 7/3 at idx2: 7->4.6667 (idx3), 11->7.8333 (idx4)
        # MACD line idx2..4: 3.16667-2.33333=0.83333, 5.72222-4.66667=1.05556, 9.24074-7.83333=1.40741
        # signal EMA2 seeds (0.83333+1.05556)/2=0.94444, then 1.40741*2/3+0.94444/3=1.25309
        line, sig, hist = ind.macd([1, 2, 4, 7, 11], 2, 3, 2)
        self.assertAlmostEqual(line, 1.407407, places=5)
        self.assertAlmostEqual(sig, 1.253086, places=5)
        self.assertAlmostEqual(hist, line - sig, places=12)
        self.assertIsNone(ind.macd([1, 2, 4], 2, 3, 2))  # needs slow + signal - 1 = 4 values
        self.assertIsNotNone(ind.macd([1, 2, 4, 7], 2, 3, 2))

    def test_macd_constant_and_validation(self):
        self.assertEqual(ind.macd([5.0] * 60), (0.0, 0.0, 0.0))
        with self.assertRaises(ValueError):
            ind.macd([1.0] * 60, 26, 12, 9)

    def test_macd_independent_of_history_length(self):
        vals = [100 + 5 * math.sin(i / 3.0) + i * 0.1 for i in range(2000)]
        self.assertEqual(ind.macd(vals), ind.macd(vals[-300:]))


if __name__ == "__main__":
    unittest.main()
