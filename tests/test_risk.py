import unittest

from tests.helpers import T0, HOUR
from tradingbot.models import Portfolio, Signal
from tradingbot.risk import RiskLimits, RiskManager

SYM = "SYNTH/USD"


def pf(ts=T0, price=100.0, cash=10000.0, equity=10000.0, qty=0.0, entry=0.0, pending=0, symbol=SYM):
    return Portfolio(symbol, ts, price, cash, equity, qty, entry, pending)


def rm(**kw):
    kw.setdefault("allowed_symbols", [SYM])
    return RiskManager(RiskLimits(**kw))


def rules(dec):
    return [v.rule for v in dec.vetoes]


class SizingLimitTests(unittest.TestCase):
    def test_max_position_fraction_caps_full_conviction(self):
        r = rm(max_position_fraction=0.25, max_order_notional=1e9)
        d = r.review(Signal.buy("x"), pf())
        self.assertEqual(len(d.orders), 1)
        self.assertAlmostEqual(d.orders[0].qty * 100, 2500.0)

    def test_half_conviction_is_half_size(self):
        r = rm(max_position_fraction=0.5, max_order_notional=1e9)
        d = r.review(Signal(0.5), pf())
        self.assertAlmostEqual(d.orders[0].qty * 100, 2500.0)

    def test_max_order_notional_resizes(self):
        r = rm(max_position_fraction=1.0, max_order_notional=500.0, min_cash_buffer=0.0)
        d = r.review(Signal.buy(), pf())
        self.assertAlmostEqual(d.orders[0].qty * 100, 500.0)
        self.assertTrue(any("max_order_notional" in n for n in d.notes))

    def test_no_buy_beyond_cap_even_if_strategy_insists(self):
        r = rm(max_position_fraction=0.25, max_order_notional=1e9)
        d = r.review(Signal.buy(), pf(cash=7500, qty=25, entry=100))  # already at cap
        self.assertEqual(d.orders, [])

    def test_min_cash_buffer_resizes_then_vetoes(self):
        r = rm(max_position_fraction=1.0, max_order_notional=1e9, min_cash_buffer=0.10, min_order_notional=1)
        d = r.review(Signal.buy(), pf(cash=1500, equity=10000, qty=85, entry=100))
        # spendable = 1500 - 1000 = 500 -> well below the 1500 asked for
        self.assertLessEqual(d.orders[0].qty * 100, 500.0)
        d2 = r.review(Signal.buy(), pf(cash=900, equity=10000, qty=50, entry=100))
        self.assertEqual(d2.orders, [])
        self.assertEqual(rules(d2), ["min_cash_buffer"])

    def test_allowlist_vetoes_other_symbols_but_allows_exit(self):
        r = rm(allowed_symbols=["BTC/USD"])
        d = r.review(Signal.buy(), pf(symbol="ETH/USD"))
        self.assertEqual(rules(d), ["symbol_allowlist"])
        d2 = r.review(Signal.flat(), pf(symbol="ETH/USD", qty=2, entry=100, cash=9800))
        self.assertEqual(len(d2.orders), 1)
        self.assertEqual(d2.orders[0].side, "sell")

    def test_empty_allowlist_vetoes_everything(self):
        r = RiskManager(RiskLimits(allowed_symbols=[]))
        self.assertEqual(rules(r.review(Signal.buy(), pf())), ["symbol_allowlist"])

    def test_short_disabled_clamps_to_flat(self):
        r = rm(allow_short=False)
        d = r.review(Signal.sell("go short"), pf())
        self.assertEqual(d.orders, [])
        d2 = r.review(Signal.sell(), pf(qty=10, entry=100, cash=9000))
        self.assertEqual(d2.orders[0].side, "sell")
        self.assertEqual(d2.orders[0].qty, 10)  # closes the long, does not go short

    def test_short_enabled_allows_negative_target(self):
        r = rm(allow_short=True, max_order_notional=1e9, max_position_fraction=0.2)
        d = r.review(Signal.sell(), pf())
        self.assertEqual(d.orders[0].side, "sell")
        self.assertAlmostEqual(d.orders[0].qty * 100, 2000.0)

    def test_small_changes_ignored_by_rebalance_band(self):
        r = rm(max_position_fraction=0.25, rebalance_band=0.15)
        # at 25 units target=25; holding 24.5 -> delta 0.5*100=50 < 0.15*2500
        self.assertEqual(r.review(Signal.buy(), pf(qty=24.5, entry=100, cash=7550)).orders, [])

    def test_order_in_flight_vetoed(self):
        r = rm()
        d = r.review(Signal.buy(), pf(pending=1))
        self.assertEqual(rules(d), ["order_in_flight"])


class ExitTests(unittest.TestCase):
    def test_stop_loss(self):
        r = rm(stop_loss=0.05, take_profit=0.0)
        d = r.review(Signal.buy(), pf(price=94.9, qty=10, entry=100, cash=9000))
        self.assertEqual(len(d.orders), 1)
        o = d.orders[0]
        self.assertEqual((o.side, o.qty, o.reduce_only), ("sell", 10, True))
        self.assertIn("stop-loss", o.reason)

    def test_stop_loss_not_triggered_inside_band(self):
        r = rm(stop_loss=0.05, take_profit=0.0, max_position_fraction=0.25)
        d = r.review(Signal.hold(), pf(price=96, qty=10, entry=100, cash=9000))
        self.assertEqual(d.orders, [])

    def test_stop_loss_for_short(self):
        r = rm(stop_loss=0.05, allow_short=True)
        d = r.review(None, pf(price=106, qty=-10, entry=100, cash=11000))
        self.assertEqual(d.orders[0].side, "buy")

    def test_take_profit(self):
        r = rm(stop_loss=0.0, take_profit=0.10)
        d = r.review(Signal.buy(), pf(price=110.5, qty=10, entry=100, cash=9000))
        self.assertIn("take-profit", d.orders[0].reason)

    def test_zero_disables_stop_and_take_profit(self):
        r = rm(stop_loss=0.0, take_profit=0.0, max_position_fraction=0.25)
        d = r.review(Signal.hold(), pf(price=10, qty=10, entry=100, cash=9000))
        self.assertEqual(d.orders, [])

    def test_exit_not_resent_while_in_flight(self):
        r = rm(stop_loss=0.05)
        d = r.review(None, pf(price=90, qty=10, entry=100, pending=1))
        self.assertEqual(d.orders, [])


class DailyLossTests(unittest.TestCase):
    def test_daily_loss_flattens_and_pauses_until_next_day(self):
        r = rm(daily_loss_limit=0.03, max_drawdown=0.5, stop_loss=0.0, take_profit=0.0)
        r.observe(T0, 10000)
        r.observe(T0 + HOUR, 9690)  # -3.1 %
        self.assertTrue(r.day_halted)
        d = r.review(Signal.buy("dip"), pf(ts=T0 + HOUR, equity=9690, qty=10, entry=100, cash=8690))
        self.assertEqual(d.orders[0].side, "sell")
        self.assertEqual(rules(d), ["daily_loss_limit"])
        d2 = r.review(Signal.buy("dip"), pf(ts=T0 + 2 * HOUR, equity=9690))
        self.assertEqual((d2.orders, rules(d2)), ([], ["daily_loss_limit"]))
        r.observe(T0 + 24 * HOUR, 9690)  # next UTC day
        self.assertFalse(r.day_halted)
        self.assertEqual(r.orders_today, 0)

    def test_loss_below_limit_does_not_halt(self):
        r = rm(daily_loss_limit=0.03, max_drawdown=0.5)
        r.observe(T0, 10000)
        r.observe(T0 + HOUR, 9750)
        self.assertFalse(r.day_halted)


class KillSwitchTests(unittest.TestCase):
    def test_drawdown_trips_kill_switch_and_flattens(self):
        events = []
        r = RiskManager(RiskLimits(max_drawdown=0.15, daily_loss_limit=0.0, allowed_symbols=[SYM]),
                        listener=lambda k, t: events.append(k))
        r.observe(T0, 10000)
        r.observe(T0 + HOUR, 11000)
        r.observe(T0 + 2 * HOUR, 9400)  # 14.5 %
        self.assertFalse(r.killed)
        r.observe(T0 + 3 * HOUR, 9350)  # 15.0 %
        self.assertTrue(r.killed)
        self.assertEqual(events, ["kill_switch"])
        d = r.review(Signal.buy("x"), pf(equity=9350, qty=10, entry=100, cash=8350))
        self.assertEqual(d.orders[0].reduce_only, True)
        self.assertEqual(rules(d), ["kill_switch"])
        self.assertIn("kill switch", d.orders[0].reason)

    def test_kill_switch_blocks_all_entries_forever(self):
        r = rm(max_drawdown=0.1)
        r.observe(T0, 10000)
        r.observe(T0 + HOUR, 8000)
        for i in range(5):
            r.observe(T0 + (2 + i) * HOUR, 20000)  # even a full recovery does not re-enable
            d = r.review(Signal.buy(), pf(ts=T0 + (2 + i) * HOUR))
            self.assertEqual(d.orders, [])
            self.assertEqual(rules(d), ["kill_switch"])

    def test_kill_switch_persists_in_state_dict(self):
        r = rm(max_drawdown=0.1)
        r.observe(T0, 10000)
        r.observe(T0 + HOUR, 8000)
        r2 = rm(max_drawdown=0.1)
        r2.load_dict(r.to_dict())
        self.assertTrue(r2.killed)
        self.assertEqual(r2.kill_reason, r.kill_reason)

    def test_manual_reset_rebases_peak(self):
        r = rm(max_drawdown=0.1)
        r.observe(T0, 10000)
        r.observe(T0 + HOUR, 8000)
        r.reset_killswitch(8000)
        self.assertFalse(r.killed)
        r.observe(T0 + 2 * HOUR, 7900)  # 1.25 % from the NEW peak: fine
        self.assertFalse(r.killed)

    def test_zero_disables_drawdown_limit(self):
        r = rm(max_drawdown=0.0, daily_loss_limit=0.0)
        r.observe(T0, 10000)
        r.observe(T0 + HOUR, 1000)
        self.assertFalse(r.killed)


class RateLimitTests(unittest.TestCase):
    def test_max_orders_per_minute(self):
        r = rm(max_orders_per_minute=2, max_orders_per_day=100, max_order_notional=1e9)
        self.assertEqual(len(r.review(Signal.buy(), pf(ts=T0)).orders), 1)
        self.assertEqual(len(r.review(Signal.buy(), pf(ts=T0 + 10)).orders), 1)
        d = r.review(Signal.buy(), pf(ts=T0 + 20))
        self.assertEqual((d.orders, rules(d)), ([], ["max_orders_per_minute"]))
        self.assertEqual(len(r.review(Signal.buy(), pf(ts=T0 + 71)).orders), 1)  # window moved on

    def test_max_orders_per_day_resets_next_day(self):
        r = rm(max_orders_per_minute=100, max_orders_per_day=2, max_order_notional=1e9)
        r.observe(T0, 10000)
        for i in range(2):
            self.assertEqual(len(r.review(Signal.buy(), pf(ts=T0 + i * HOUR)).orders), 1)
        r.observe(T0 + 3 * HOUR, 10000)
        d = r.review(Signal.buy(), pf(ts=T0 + 3 * HOUR))
        self.assertEqual(rules(d), ["max_orders_per_day"])
        r.observe(T0 + 25 * HOUR, 10000)
        self.assertEqual(len(r.review(Signal.buy(), pf(ts=T0 + 25 * HOUR)).orders), 1)

    def test_exits_are_never_rate_limited(self):
        r = rm(max_orders_per_minute=1, max_orders_per_day=1, max_order_notional=1e9)
        r.review(Signal.buy(), pf(ts=T0))
        d = r.review(Signal.flat("exit"), pf(ts=T0 + 5, qty=25, entry=100, cash=7500))
        self.assertEqual(len(d.orders), 1)
        self.assertEqual(d.vetoes, [])
        d = r.review(None, pf(ts=T0 + 6, price=80, qty=25, entry=100, cash=7500))  # stop-loss
        self.assertEqual(len(d.orders), 1)

    def test_veto_counts_accumulate_and_persist(self):
        r = rm()
        r.review(Signal.buy(), pf(symbol="NOPE/USD"))
        r.review(Signal.buy(), pf(symbol="NOPE/USD"))
        self.assertEqual(r.veto_counts, {"symbol_allowlist": 2})
        r2 = rm()
        r2.load_dict(r.to_dict())
        self.assertEqual(r2.veto_counts, {"symbol_allowlist": 2})


class SignalTests(unittest.TestCase):
    def test_signal_validation(self):
        for bad in (1.5, -2, float("nan")):
            with self.assertRaises(ValueError):
                Signal(bad)
        self.assertEqual(Signal.hold().action, "HOLD")
        self.assertEqual(Signal.buy().action, "BUY")
        self.assertEqual(Signal.sell().action, "SELL")
        self.assertEqual(Signal.flat().action, "FLAT")


if __name__ == "__main__":
    unittest.main()
