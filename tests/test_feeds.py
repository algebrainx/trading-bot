import os
import tempfile
import unittest

from tests.helpers import make_fake_ccxt
from tradingbot.feeds import CcxtFeed, CsvReplayFeed, FeedError, SyntheticFeed, write_csv


class SyntheticFeedTests(unittest.TestCase):
    def test_deterministic_and_labelled(self):
        a = SyntheticFeed(seed=7, n_bars=300).generate()
        b = SyntheticFeed(seed=7, n_bars=300).generate()
        c = SyntheticFeed(seed=8, n_bars=300).generate()
        self.assertEqual(a, b)
        self.assertNotEqual(a, c)
        self.assertTrue(SyntheticFeed().label.startswith("SYNTHETIC"))

    def test_bars_are_sane(self):
        bars = SyntheticFeed(seed=3, n_bars=1500).generate()
        self.assertEqual(len(bars), 1500)
        for prev, b in zip(bars, bars[1:]):
            self.assertGreater(b.ts, prev.ts)
        for b in bars:
            self.assertGreaterEqual(b.high, max(b.open, b.close))
            self.assertLessEqual(b.low, min(b.open, b.close))
            self.assertGreater(b.low, 0)


class CsvFeedTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def write(self, text, name="d.csv"):
        p = os.path.join(self.tmp.name, name)
        with open(p, "w", encoding="utf-8", newline="") as fh:
            fh.write(text)
        return p

    def test_roundtrip_via_write_csv(self):
        bars = SyntheticFeed(seed=1, n_bars=50).generate()
        p = os.path.join(self.tmp.name, "x.csv")
        write_csv(p, bars)
        self.assertEqual(list(CsvReplayFeed(p, "X").bars()), bars)

    def test_iso_timestamps_and_case_insensitive_header(self):
        p = self.write("Date,Open,High,Low,Close\n2024-01-01T00:00:00Z,1,2,0.5,1.5\n2024-01-01T01:00:00Z,1.5,2,1,1.2\n")
        bars = list(CsvReplayFeed(p, "X").bars())
        self.assertEqual(bars[1].ts - bars[0].ts, 3600)
        self.assertEqual(bars[0].volume, 0.0)

    def test_errors_are_clear(self):
        cases = {
            "missing column": "timestamp,open,high,low\n1,1,1,1\n",
            "increasing": "timestamp,open,high,low,close\n2,1,1,1,1\n1,1,1,1,1\n",
            "inconsistent OHLC": "timestamp,open,high,low,close\n1,5,1,1,1\n",
            "must be > 0": "timestamp,open,high,low,close\n1,0,1,0,1\n",
            "no data rows": "timestamp,open,high,low,close\n",
            "line 2": "timestamp,open,high,low,close\n1,a,1,1,1\n",
        }
        for needle, text in cases.items():
            with self.subTest(needle):
                with self.assertRaises(FeedError) as cm:
                    list(CsvReplayFeed(self.write(text), "X").bars())
                self.assertIn(needle, str(cm.exception))
        with self.assertRaises(FeedError):
            list(CsvReplayFeed(os.path.join(self.tmp.name, "nope.csv"), "X").bars())

    def test_delay_uses_injected_sleep(self):
        p = os.path.join(self.tmp.name, "x.csv")
        write_csv(p, SyntheticFeed(n_bars=3).generate())
        slept = []
        list(CsvReplayFeed(p, "X", delay=2.5, sleep=slept.append).bars())
        self.assertEqual(slept, [2.5, 2.5, 2.5])


class CcxtFeedTests(unittest.TestCase):
    def test_public_only_sandbox_and_drops_forming_candle(self):
        rec = {}
        feed = CcxtFeed("fakex", "BTC/USDT", "1h", sandbox=True, poll_seconds=0.01, history=20,
                        ccxt_module=make_fake_ccxt(rec, n_hist=25), sleep=lambda s: None, max_polls=3)
        bars = list(feed.bars())
        self.assertEqual(feed.warmup, 19)
        self.assertEqual(len(bars), 19 + 3)
        self.assertEqual(rec["configs"][0], {"enableRateLimit": True})  # no credentials ever
        self.assertTrue(rec["sandbox"])
        ts = [b.ts for b in bars]
        self.assertEqual(ts, sorted(set(ts)))

    def test_missing_ccxt_is_a_clear_error(self):
        import builtins
        real = builtins.__import__

        def fake_import(name, *a, **k):
            if name == "ccxt":
                raise ImportError("no ccxt")
            return real(name, *a, **k)

        builtins.__import__ = fake_import
        try:
            with self.assertRaises(FeedError) as cm:
                list(CcxtFeed("binance", "BTC/USDT").bars())
        finally:
            builtins.__import__ = real
        self.assertIn("pip install ccxt", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
