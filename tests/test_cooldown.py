"""Loss-streak / stop-out cooldown: counting, blocking, exits stay open, persistence across restarts."""
import contextlib
import io
import json
import os
import tempfile
import unittest

from tests.helpers import HOUR, T0, AlwaysLong, ListFeed, ScriptStrategy, bars_from_opens, close_logging, make_engine, quiet_logging
from tests.test_risk import pf, rm, rules
from tradingbot import cli
from tradingbot.config import ConfigError, validate
from tradingbot.feeds import SyntheticFeed
from tradingbot.models import Signal
from tradingbot.risk import RiskLimits
from tradingbot.strategies import create


def cd_rm(**kw):
    kw.setdefault("loss_streak_limit", 3)
    kw.setdefault("cooldown_bars", 4)
    kw.setdefault("max_order_notional", 1e9)
    kw.setdefault("stop_loss", 0.0)
    kw.setdefault("take_profit", 0.0)
    return rm(**kw)


def bar(r, i, equity=10000.0):
    r.observe(T0 + i * HOUR, equity)


def try_buy(r, i):
    return r.review(Signal.buy(), pf(ts=T0 + i * HOUR))


class LossStreakTests(unittest.TestCase):
    def test_n_losses_block_exactly_m_bars(self):
        r = cd_rm()
        bar(r, 0)
        bar(r, 1)
        for _ in range(3):
            r.record_trade(-5.0)  # three losing closing fills realised at the open of bar 2
        self.assertEqual(r.cooldown_bars_left, 5)  # M bars + the bar the loss is booked on is not counted again
        blocked = []
        for i in range(2, 8):
            bar(r, i)
            d = try_buy(r, i)
            blocked.append(rules(d) == ["cooldown"] and d.orders == [])
            if not blocked[-1]:
                self.assertEqual(len(d.orders), 1)
                break
        self.assertEqual(blocked, [True, True, True, True, False])  # bars 2..5 blocked, bar 6 trades
        self.assertEqual(r.veto_counts["cooldown"], 4)

    def test_veto_reason_is_logged_text(self):
        r = cd_rm(loss_streak_limit=2, cooldown_bars=3)
        bar(r, 0)
        r.record_trade(-1.0)
        r.record_trade(-1.0)
        bar(r, 1)
        d = try_buy(r, 1)
        self.assertIn("2 consecutive losing trades", d.vetoes[0].detail)
        self.assertIn("more bar(s)", d.vetoes[0].detail)

    def test_a_win_resets_the_streak(self):
        r = cd_rm(loss_streak_limit=3)
        bar(r, 0)
        for pnl in (-1, -1, 2, -1, -1):
            r.record_trade(float(pnl))
        self.assertEqual((r.loss_streak, r.cooldown_bars_left), (2, 0))
        bar(r, 1)
        self.assertEqual(len(try_buy(r, 1).orders), 1)

    def test_breakeven_trades_are_ignored(self):
        r = cd_rm(loss_streak_limit=2)
        bar(r, 0)
        for pnl in (-1.0, 0.0, 0.0, -1.0):
            r.record_trade(pnl)
        self.assertGreater(r.cooldown_bars_left, 0)

    def test_streak_restarts_after_the_pause(self):
        r = cd_rm(loss_streak_limit=2, cooldown_bars=2)
        bar(r, 0)
        r.record_trade(-1.0)
        r.record_trade(-1.0)
        self.assertEqual(r.loss_streak, 0)
        for i in range(1, 5):
            bar(r, i)
        self.assertEqual(r.cooldown_bars_left, 0)
        r.record_trade(-1.0)  # one loss alone does not pause again
        self.assertEqual(r.cooldown_bars_left, 0)
        r.record_trade(-1.0)
        self.assertGreater(r.cooldown_bars_left, 0)

    def test_off_by_default(self):
        r = rm(stop_loss=0.0, take_profit=0.0)
        bar(r, 0)
        for _ in range(20):
            r.record_trade(-10.0)
        bar(r, 1)
        self.assertEqual(len(try_buy(r, 1).orders), 1)
        self.assertEqual(r.cooldown_bars_left, 0)

    def test_exits_and_reductions_stay_possible_during_the_pause(self):
        r = cd_rm(loss_streak_limit=1, cooldown_bars=5)
        bar(r, 0)
        r.record_trade(-1.0)
        bar(r, 1)
        held = dict(ts=T0 + HOUR, qty=20, entry=100, cash=8000)
        d = r.review(Signal.flat("exit"), pf(**held))
        self.assertEqual([(o.side, o.qty) for o in d.orders], [("sell", 20)])
        d = r.review(Signal(0.2), pf(**held))  # reduce to a smaller target
        self.assertEqual([o.side for o in d.orders], ["sell"])
        self.assertEqual(r.veto_counts.get("cooldown", 0), 0)
        d = r.review(Signal.buy(), pf(**held))  # but adding is blocked
        self.assertEqual((d.orders, rules(d)), ([], ["cooldown"]))

    def test_listener_is_told(self):
        events = []
        r = cd_rm(loss_streak_limit=1)
        r.listener = lambda kind, text: events.append((kind, text))
        bar(r, 0)
        r.record_trade(-1.0)
        self.assertEqual(events[0][0], "cooldown")
        self.assertIn("1 consecutive losing trades", events[0][1])

    def test_observe_is_idempotent_per_bar(self):
        r = cd_rm()
        bar(r, 0)
        bar(r, 0)
        bar(r, 1)
        self.assertEqual(r.bar_count, 2)


class StopOutTests(unittest.TestCase):
    held = dict(qty=10, entry=100, cash=9000)

    def test_stop_loss_starts_cooldown_when_enabled(self):
        r = cd_rm(loss_streak_limit=0, cooldown_on_stop_out=True, stop_loss=0.05, cooldown_bars=3)
        bar(r, 0)
        d = r.review(None, pf(ts=T0, price=94, **self.held))
        self.assertEqual(len(d.orders), 1)
        self.assertEqual(r.cooldown_bars_left, 4)
        for i in (1, 2, 3):
            bar(r, i)
            self.assertEqual(rules(try_buy(r, i)), ["cooldown"])
        bar(r, 4)
        self.assertEqual(len(try_buy(r, 4).orders), 1)

    def test_not_enabled_means_no_pause(self):
        r = cd_rm(loss_streak_limit=0, cooldown_on_stop_out=False, stop_loss=0.05)
        bar(r, 0)
        r.review(None, pf(ts=T0, price=94, **self.held))
        self.assertEqual(r.cooldown_bars_left, 0)

    def test_take_profit_is_not_a_stop_out(self):
        r = cd_rm(loss_streak_limit=0, cooldown_on_stop_out=True, take_profit=0.1)
        bar(r, 0)
        d = r.review(None, pf(ts=T0, price=111, **self.held))
        self.assertEqual(len(d.orders), 1)
        self.assertEqual(r.cooldown_bars_left, 0)

    def test_trailing_and_atr_stops_count_as_stop_outs(self):
        r = cd_rm(loss_streak_limit=0, cooldown_on_stop_out=True, trailing_stop=0.05)
        bar(r, 0)
        r.review(None, pf(ts=T0, price=120, **self.held))
        d = r.review(None, pf(ts=T0, price=113, **self.held))
        self.assertIn("trailing-stop", d.orders[0].reason)
        self.assertGreater(r.cooldown_bars_left, 0)
        a = cd_rm(loss_streak_limit=0, cooldown_on_stop_out=True, sizing_mode="atr", atr_stop_mult=2.0)
        bar(a, 0)
        first = pf(ts=T0, price=100, **self.held)
        first.extras["atr"] = 2.0
        a.review(None, first)
        hit = pf(ts=T0, price=95.9, **self.held)
        hit.extras["atr"] = 2.0
        self.assertEqual(len(a.review(None, hit).orders), 1)
        self.assertGreater(a.cooldown_bars_left, 0)

    def test_exit_still_in_flight_does_not_extend_the_pause(self):
        r = cd_rm(loss_streak_limit=0, cooldown_on_stop_out=True, stop_loss=0.05, cooldown_bars=3)
        bar(r, 0)
        r.review(None, pf(ts=T0, price=94, **self.held))
        until = r.cooldown_until
        bar(r, 1)
        d = r.review(None, pf(ts=T0 + HOUR, price=93, pending=1, **self.held))
        self.assertEqual(d.orders, [])
        self.assertEqual(r.cooldown_until, until)


class PersistenceTests(unittest.TestCase):
    def test_state_dict_roundtrip_keeps_pause_and_streak(self):
        r = cd_rm(loss_streak_limit=3, cooldown_bars=4)
        bar(r, 0)
        r.record_trade(-1.0)
        r.record_trade(-1.0)
        r.record_trade(-1.0)
        r.record_trade(-1.0)  # new streak: 1
        bar(r, 1)
        saved = json.loads(json.dumps(r.to_dict()))
        r2 = cd_rm(loss_streak_limit=3, cooldown_bars=4)
        r2.load_dict(saved)
        self.assertEqual((r2.loss_streak, r2.cooldown_bars_left, r2.cooldown_reason),
                         (1, r.cooldown_bars_left, r.cooldown_reason))
        self.assertEqual(rules(try_buy(r2, 1)), ["cooldown"])
        for i in range(2, 6):
            bar(r2, i)
        self.assertEqual(len(try_buy(r2, 5).orders), 1)  # expires on the same bar as without a restart

    def test_old_state_without_cooldown_fields_loads(self):
        r = cd_rm()
        d = r.to_dict()
        for k in ("bar_count", "last_obs_ts", "loss_streak", "cooldown_until", "cooldown_reason"):
            del d[k]
        r2 = cd_rm()
        r2.load_dict(d)
        self.assertEqual((r2.bar_count, r2.cooldown_bars_left), (0, 0))


class EngineCooldownTests(unittest.TestCase):
    def setUp(self):
        quiet_logging()
        self.addCleanup(close_logging)

    def limits(self, **kw):
        base = dict(stop_loss=0.05, take_profit=0.0, max_order_notional=1e9, allowed_symbols=["SYNTH/USD"])
        base.update(kw)
        return RiskLimits(**base)

    def buys_after_first_sell(self, res):
        sells = [t for t in res.trades if t["side"] == "sell"]
        self.assertTrue(sells)
        return [t["ts"] for t in res.trades if t["side"] == "buy" and t["ts"] > sells[0]["ts"]]

    def test_stop_out_pauses_re_entry_for_m_bars(self):
        bars = bars_from_opens([100.0] * 6 + [90.0] * 30)
        plain = make_engine(bars, AlwaysLong(), limits=self.limits()).run()
        self.assertEqual(self.buys_after_first_sell(plain)[0], T0 + 8 * HOUR)
        paused = make_engine(bars, AlwaysLong(), limits=self.limits(cooldown_on_stop_out=True, cooldown_bars=5))
        res = paused.run()
        # stop-out decided on the close of bar 6, fill at the open of bar 7, no entry decisions on bars 7..11
        self.assertEqual(self.buys_after_first_sell(res)[0], T0 + 13 * HOUR)
        self.assertEqual(res.summary["risk_vetoes"].get("cooldown"), 5)

    def test_consecutive_losing_trades_pause_the_next_entry(self):
        opens = [100.0 - 0.5 * i for i in range(30)]
        script = {0: Signal.buy(), 2: Signal.flat(), 3: Signal.buy(), 5: Signal.flat(), 6: Signal.buy(),
                  9: Signal.flat()}
        lim = dict(stop_loss=0.0, min_cash_buffer=0.0)
        plain = make_engine(bars_from_opens(opens), ScriptStrategy(dict(script)), limits=self.limits(**lim)).run()
        paused = make_engine(bars_from_opens(opens), ScriptStrategy(dict(script)),
                             limits=self.limits(loss_streak_limit=2, cooldown_bars=3, **lim)).run()
        buys = lambda r: len([t for t in r.trades if t["side"] == "buy"])  # noqa: E731
        self.assertEqual(buys(plain), 3)
        self.assertEqual(buys(paused), 2)  # the third entry (bar 6) fell into the pause
        self.assertEqual(paused.summary["risk_vetoes"], {"cooldown": 1})

    def test_restart_in_the_middle_of_a_pause_gives_identical_trades(self):
        data = SyntheticFeed(seed=17, n_bars=600).generate()
        lim = lambda: self.limits(stop_loss=0.02, loss_streak_limit=2, cooldown_on_stop_out=True,  # noqa: E731
                                  cooldown_bars=12)
        strat = lambda: create("sma_cross", {"fast": 3, "slow": 10})  # noqa: E731
        lefts = []
        holder = {}
        feed = ListFeed(data, on_bar=lambda i, b: lefts.append(holder["e"].risk.cooldown_bars_left))
        holder["e"] = make_engine(data, strat(), limits=lim(), feed=feed)
        full = holder["e"].run()
        cut = next((i + 1 for i, left in enumerate(lefts) if left >= 3), None)
        self.assertIsNotNone(cut, "test data never produced a pause")
        self.assertGreater(full.summary["risk_vetoes"].get("cooldown", 0), 0)
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "s.json")
            first = make_engine(data[:cut], strat(), limits=lim(), state_path=path)
            first.run()
            self.assertGreater(first.risk.cooldown_bars_left, 0)
            second = make_engine(data, strat(), limits=lim(), state_path=path)
            second.run()
            self.assertEqual(first.trades + second.trades, full.trades)
            self.assertEqual(second.risk.veto_counts, holder["e"].risk.veto_counts)

    def test_future_data_cannot_change_past_decisions(self):
        data = SyntheticFeed(seed=5, n_bars=500).generate()
        lim = lambda: self.limits(stop_loss=0.02, loss_streak_limit=2, cooldown_bars=10)  # noqa: E731

        def trades(n):
            return make_engine(data[:n], create("sma_cross", {"fast": 3, "slow": 10}), limits=lim()).run().trades

        short, full = trades(300), trades(500)
        self.assertGreater(len(short), 2)
        self.assertEqual(full[:len(short)], short)


class CooldownConfigTests(unittest.TestCase):
    def test_defaults_off(self):
        c = validate({})
        self.assertEqual((c.risk.loss_streak_limit, c.risk.cooldown_on_stop_out, c.risk.cooldown_bars), (0, False, 24))

    def test_valid_and_invalid(self):
        validate({"risk": {"loss_streak_limit": 3, "cooldown_on_stop_out": True, "cooldown_bars": 6}})
        for risk, needle in [({"loss_streak_limit": -1}, "risk.loss_streak_limit must be >= 0"),
                             ({"loss_streak_limit": 1.5}, "risk.loss_streak_limit must be an integer"),
                             ({"cooldown_bars": 0}, "risk.cooldown_bars must be >= 1"),
                             ({"cooldown_on_stop_out": "yes"}, "risk.cooldown_on_stop_out must be true or false")]:
            with self.subTest(risk):
                with self.assertRaises(ConfigError) as cm:
                    validate({"risk": risk})
                self.assertIn(needle, str(cm.exception))


class CooldownCliTests(unittest.TestCase):
    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stderr(err):
            code = cli.main(list(argv), env={}, out=out)
        close_logging()
        return code, out.getvalue(), err.getvalue()

    def test_flags_and_status(self):
        with tempfile.TemporaryDirectory() as d:
            st = os.path.join(d, "s.json")
            code, out, err = self.run_cli("paper", "--quiet", "--bars", "300", "--seed", "4", "--state", st,
                                          "--loss-streak-limit", "2", "--cooldown-bars", "6",
                                          "--cooldown-on-stop-out", "--stop-loss", "0.01")
            self.assertEqual(code, 0, err)
            status = json.loads(self.run_cli("status", "--state", st, "--json")[1])
            self.assertEqual(set(status["cooldown"]), {"bars_left", "reason", "loss_streak"})
            code, _, err = self.run_cli("backtest", "--quiet", "--cooldown-bars", "0", "--out", os.path.join(d, "o"))
            self.assertEqual(code, 1)
            self.assertIn("cooldown_bars", err)


if __name__ == "__main__":
    unittest.main()
