import random
import unittest

from tests.helpers import T0, HOUR
from tradingbot.broker import BrokerError, PaperBroker
from tradingbot.models import Bar, Order

SYM = "SYNTH/USD"


def bar(i, o, h=None, l=None, c=None):
    c = o if c is None else c
    return Bar(T0 + i * HOUR, o, h or max(o, c), l or min(o, c), c, 1.0)


def order(oid, side, qty, ts=T0, **kw):
    return Order(oid, SYM, side, qty, ts=ts, **kw)


class PaperBrokerTests(unittest.TestCase):
    def test_market_order_fills_at_next_open_with_slippage_and_fee(self):
        b = PaperBroker(10000, fee_bps=10, slippage_bps=50)
        b.submit(order("a", "buy", 10, ts=T0))
        self.assertEqual(b.advance(SYM, bar(0, 100)), [])  # same bar: no fill (no lookahead)
        fills = b.advance(SYM, bar(1, 110, c=120))
        self.assertEqual(len(fills), 1)
        f = fills[0]
        self.assertAlmostEqual(f.price, 110 * 1.005)
        self.assertAlmostEqual(f.fee, 10 * 110 * 1.005 * 0.001)
        self.assertAlmostEqual(b.cash, 10000 - 10 * f.price - f.fee)
        self.assertEqual(b.position(SYM).qty, 10)

    def test_sell_gets_worse_price(self):
        b = PaperBroker(10000, fee_bps=0, slippage_bps=100)
        b.submit(order("a", "buy", 10, ts=T0))
        b.advance(SYM, bar(1, 100))
        b.submit(order("b", "sell", 10, ts=T0 + HOUR))
        f = b.advance(SYM, bar(2, 100))[0]
        self.assertAlmostEqual(f.price, 99.0)
        self.assertAlmostEqual(f.realized, 10 * (99.0 - 101.0))

    def test_insufficient_cash_rejected_not_resized(self):
        b = PaperBroker(1000, fee_bps=0, slippage_bps=0)
        b.submit(order("a", "buy", 20, ts=T0))
        f = b.advance(SYM, bar(1, 100))[0]
        self.assertEqual(f.status, "rejected")
        self.assertIn("insufficient cash", f.reason)
        self.assertEqual(b.cash, 1000)
        self.assertEqual(b.position(SYM).qty, 0)

    def test_short_rejected_when_disabled_allowed_when_enabled(self):
        b = PaperBroker(1000, allow_short=False)
        b.submit(order("a", "sell", 1, ts=T0))
        self.assertEqual(b.advance(SYM, bar(1, 100))[0].status, "rejected")
        s = PaperBroker(1000, fee_bps=0, slippage_bps=0, allow_short=True)
        s.submit(order("a", "sell", 2, ts=T0))
        f = s.advance(SYM, bar(1, 100))[0]
        self.assertEqual(f.status, "filled")
        self.assertEqual(s.position(SYM).qty, -2)
        self.assertAlmostEqual(s.cash, 1200)
        s.submit(order("b", "buy", 2, ts=T0 + HOUR))
        f2 = s.advance(SYM, bar(2, 90))[0]
        self.assertAlmostEqual(f2.realized, 20.0)
        self.assertAlmostEqual(s.cash, 1020)

    def test_duplicate_order_id_ignored(self):
        b = PaperBroker(10000)
        b.submit(order("dup", "buy", 1, ts=T0))
        b.submit(order("dup", "buy", 1, ts=T0))
        self.assertEqual(b.pending_count(SYM), 1)
        self.assertEqual(b.duplicates_ignored, 1)
        b.advance(SYM, bar(1, 100))
        b.submit(order("dup", "buy", 1, ts=T0))  # already filled earlier: still ignored
        self.assertEqual(b.pending_count(SYM), 0)
        self.assertEqual(b.position(SYM).qty, 1)

    def test_order_created_on_same_bar_never_fills_on_that_bar(self):
        b = PaperBroker(10000)
        b.submit(order("a", "buy", 1, ts=T0 + HOUR))
        self.assertEqual(b.advance(SYM, bar(1, 100)), [])
        self.assertEqual(b.pending_count(SYM), 1)
        self.assertEqual(len(b.advance(SYM, bar(2, 100))), 1)

    def test_limit_buy_fills_at_limit_when_touched_else_expires(self):
        b = PaperBroker(10000, fee_bps=0, slippage_bps=0, ttl_bars=2)
        b.submit(order("l", "buy", 1, ts=T0, type="limit", limit_price=95.0))
        self.assertEqual(b.advance(SYM, bar(1, 100, l=99)), [])
        f = b.advance(SYM, bar(2, 100, l=94))[0]
        self.assertEqual((f.status, f.price), ("filled", 95.0))
        b.submit(order("m", "buy", 1, ts=T0 + 2 * HOUR, type="limit", limit_price=50.0))
        b.advance(SYM, bar(3, 100))
        exp = b.advance(SYM, bar(4, 100))
        self.assertEqual(exp[0].status, "expired")
        self.assertEqual(b.pending_count(SYM), 0)

    def test_limit_gap_fills_at_better_open(self):
        b = PaperBroker(10000, fee_bps=0, slippage_bps=0)
        b.submit(order("l", "buy", 1, ts=T0, type="limit", limit_price=95.0))
        self.assertEqual(b.advance(SYM, bar(1, 90))[0].price, 90)

    def test_reduce_only_never_opens_or_flips(self):
        b = PaperBroker(10000, allow_short=True)
        b.submit(order("r", "sell", 5, ts=T0, reduce_only=True))
        self.assertEqual(b.advance(SYM, bar(1, 100))[0].status, "rejected")
        b.submit(order("b", "buy", 2, ts=T0 + HOUR))
        b.advance(SYM, bar(2, 100))
        b.submit(order("r2", "sell", 5, ts=T0 + 2 * HOUR, reduce_only=True))
        f = b.advance(SYM, bar(3, 100))[0]
        self.assertEqual(f.qty, 2)
        self.assertEqual(b.position(SYM).qty, 0)

    def test_invalid_orders_raise(self):
        b = PaperBroker(1000)
        for bad in (order("x", "buy", 0), order("y", "buy", float("nan")), order("z", "hold", 1),
                    order("l", "buy", 1, type="limit")):
            with self.assertRaises(BrokerError):
                b.submit(bad)

    def test_state_roundtrip(self):
        b = PaperBroker(10000)
        b.submit(order("a", "buy", 3, ts=T0))
        b.advance(SYM, bar(1, 100))
        b.submit(order("b", "buy", 1, ts=T0 + HOUR))
        d = b.to_dict()
        c = PaperBroker(1)
        c.load_dict(d)
        self.assertEqual(c.to_dict(), d)
        self.assertTrue(c.has_order("a") and c.has_order_prefix("b"))
        self.assertEqual(c.pending_count(SYM), 1)


class AccountingTests(unittest.TestCase):
    def test_fill_pnl_reconciles_with_equity(self):
        b = PaperBroker(10000, fee_bps=10, slippage_bps=5)
        b.submit(order("a", "buy", 10, ts=T0))
        f1 = b.advance(SYM, bar(1, 100, c=104))
        b.submit(order("b", "sell", 10, ts=T0 + HOUR))
        f2 = b.advance(SYM, bar(2, 110, c=110))
        fills = f1 + f2
        self.assertEqual(b.position(SYM).qty, 0)
        self.assertAlmostEqual(sum(f.net_pnl for f in fills), b.equity() - 10000, places=9)
        self.assertAlmostEqual(b.fees_paid, sum(f.fee for f in fills))

    def test_property_equity_never_drifts(self):
        """Seeded randomized order flow (long/short, partial closes, flips, rejects):
        equity is always rebuilt exactly from an independent ledger of the fills."""
        for seed in range(40):
            rng = random.Random(seed)
            allow_short = bool(seed % 2)
            b = PaperBroker(5000, fee_bps=rng.uniform(0, 30), slippage_bps=rng.uniform(0, 20),
                            allow_short=allow_short)
            fills = []
            px = 100.0
            for i in range(1, 250):
                o = px
                c = max(1.0, o * (1 + rng.gauss(0, 0.02)))
                if rng.random() < 0.5:
                    b.submit(Order("o%d-%d" % (seed, i), SYM, rng.choice(["buy", "sell"]),
                                   rng.uniform(0.01, 30), ts=T0 + (i - 1) * HOUR,
                                   reduce_only=rng.random() < 0.2))
                fills += [f for f in b.advance(SYM, bar(i, o, max(o, c), min(o, c), c)) if f.status == "filled"]
                px = c
                signed = sum(f.qty if f.side == "buy" else -f.qty for f in fills)
                cash = 5000 + sum(-(f.qty if f.side == "buy" else -f.qty) * f.price - f.fee for f in fills)
                ledger_equity = cash + signed * c
                self.assertAlmostEqual(b.position(SYM).qty, signed, places=6)
                self.assertAlmostEqual(b.cash, cash, places=6)
                self.assertAlmostEqual(b.equity({SYM: c}), ledger_equity, places=6)
                self.assertAlmostEqual(b.equity({SYM: c}), b.cash + b.position(SYM).qty * c, places=9)
                # equity change == realized(net of all fees) + unrealized
                self.assertAlmostEqual(b.equity({SYM: c}) - 5000,
                                       b.realized - b.fees_paid + b.unrealized({SYM: c}), places=6)
                if not allow_short:
                    self.assertGreaterEqual(b.position(SYM).qty, -1e-9)
                self.assertGreaterEqual(b.cash, -1e-6 if not allow_short else -1e12)


if __name__ == "__main__":
    unittest.main()
