import json
import os
import tempfile
import unittest

from tests.helpers import (AlwaysLong, ListFeed, ScriptStrategy, SimulatedCrash, T0, HOUR, bars_from_opens,
                           flat_bars, make_engine, quiet_logging, close_logging)
from tradingbot.app import build_engine, build_feed, build_paper_broker
from tradingbot.config import load_config
from tradingbot.engine import write_outputs
from tradingbot.feeds import SyntheticFeed
from tradingbot.models import Signal
from tradingbot.risk import RiskLimits
from tradingbot.state import StateError
from tradingbot.strategies import create


def synth_cfg(**risk):
    raw = {"risk": risk, "data": {"bars": 700, "seed": 11}}
    return load_config(None, {"data.bars": 700, "data.seed": 11, **{"risk." + k: v for k, v in risk.items()}})


def engine_from_cfg(cfg, state_path, feed=None, **kw):
    feed = feed or build_feed(cfg)
    return build_engine(cfg, "paper", feed, build_paper_broker(cfg), state_path, record=False, env={},
                        durable=False, **kw)


class EngineBase(unittest.TestCase):
    def setUp(self):
        quiet_logging()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(close_logging)

    def path(self, name="state.json"):
        return os.path.join(self.tmp.name, name)


class NoLookaheadTests(EngineBase):
    def test_fill_happens_at_next_bar_open_not_signal_bar(self):
        opens = [100, 100, 100, 100, 100, 130, 100, 100]
        closes = [100, 100, 100, 100, 120, 130, 100, 100]  # bar 4 closes at 120, bar 5 opens at 130
        bars = bars_from_opens(opens, closes)
        strat = ScriptStrategy({4: Signal.buy("test")})
        eng = make_engine(bars, strat, slippage_bps=0, fee_bps=0,
                          limits=RiskLimits(max_position_fraction=0.5, max_order_notional=1e9))
        res = eng.run()
        buy = res.trades[0]
        self.assertEqual(buy["ts"], bars[5].ts)           # filled one bar later
        self.assertEqual(buy["price"], 130.0)            # at that bar's open
        self.assertNotEqual(buy["price"], bars[4].close)  # not at the close it was decided on

    def test_strategy_only_sees_bars_up_to_now(self):
        bars = bars_from_opens([100 + i for i in range(30)])
        strat = ScriptStrategy({})
        make_engine(bars, strat).run()
        self.assertEqual(strat.seen, list(range(1, 31)))

    def test_future_data_cannot_change_past_decisions(self):
        data = SyntheticFeed(seed=5, n_bars=500).generate()

        def trades(n):
            e = make_engine(data[:n], create("sma_cross", {}), limits=RiskLimits(max_order_notional=1e9))
            return e.run().trades

        short, full = trades(300), trades(500)
        self.assertGreater(len(short), 2)
        self.assertEqual(full[:len(short)], short)


class DeterminismAndAccountingTests(EngineBase):
    def test_replay_is_deterministic(self):
        outs = []
        for _ in range(2):
            cfg = synth_cfg()
            r = engine_from_cfg(cfg, None, ).run()
            outs.append((r.trades, r.summary))
        self.assertEqual(outs[0], outs[1])

    def test_backtest_equity_reconciles_and_trade_pnl_sums_to_equity_change(self):
        for strat_name in ("sma_cross", "rsi_reversion", "donchian_breakout", "grid_dca",
                  "bollinger_meanrev", "macd_momentum"):
            with self.subTest(strat_name):
                cfg = load_config(None, {"data.bars": 900, "data.seed": 21, "strategy.name": strat_name})
                eng = build_engine(cfg, "backtest", build_feed(cfg), build_paper_broker(cfg), None,
                                   close_at_end=True, env={})
                res = eng.run()
                b = eng.broker
                self.assertEqual(b.position(cfg.general.symbol).qty, 0)  # flat -> everything realized
                final = b.equity({cfg.general.symbol: eng.last_close})
                self.assertAlmostEqual(b.cash, final, places=6)           # cash + positions value == equity
                self.assertAlmostEqual(sum(t["net_pnl"] for t in res.trades), final - 10000.0, places=6)
                self.assertAlmostEqual(sum(t["fee"] for t in res.trades), b.fees_paid, places=6)
                last = res.equity_rows[-1]
                self.assertAlmostEqual(last["equity"], final, places=6)

    def test_write_outputs(self):
        cfg = synth_cfg()
        eng = build_engine(cfg, "backtest", build_feed(cfg), build_paper_broker(cfg), None, close_at_end=True, env={})
        res = eng.run()
        paths = write_outputs(res, self.path("out"))
        for p in paths.values():
            self.assertTrue(os.path.getsize(p) > 10)
        with open(paths["summary"]) as fh:
            s = json.load(fh)
        self.assertTrue(s["synthetic_data"])
        self.assertIn("fees_paid", s)
        with open(paths["trades"]) as fh:
            self.assertEqual(len(fh.read().strip().splitlines()) - 1, len(res.trades))


class KillSwitchEngineTests(EngineBase):
    def crash_bars(self):
        return bars_from_opens([100.0] * 12 + [100 - 3 * i for i in range(1, 12)] + [60.0] * 30)

    def limits(self):
        return RiskLimits(max_position_fraction=1.0, max_order_notional=1e9, min_cash_buffer=0.0,
                          stop_loss=0.0, take_profit=0.0, daily_loss_limit=0.0, max_drawdown=0.20,
                          allowed_symbols=["SYNTH/USD"])

    def test_kill_switch_halts_flattens_and_persists_across_restart(self):
        p = self.path()
        eng = make_engine(None, AlwaysLong(), self.limits(), p, feed=ListFeed(self.crash_bars()))
        res = eng.run()
        self.assertEqual(res.status, "halted")
        self.assertTrue(eng.risk.killed)
        self.assertEqual(eng.broker.position("SYNTH/USD").qty, 0)  # flattened
        fills_before = eng.broker.fill_count
        self.assertGreater(fills_before, 1)
        # restart with the same state file: still halted, places NO new orders
        eng2 = make_engine(None, AlwaysLong(), self.limits(), p, feed=ListFeed(self.crash_bars()))
        self.assertTrue(eng2.risk.killed)
        res2 = eng2.run()
        self.assertEqual(res2.status, "halted")
        self.assertEqual(eng2.broker.fill_count, fills_before)
        self.assertEqual(eng2.bars_processed, eng.bars_processed)
        # the state file says so
        with open(p) as fh:
            self.assertTrue(json.load(fh)["risk"]["killed"])

    def test_killed_bot_ignores_later_buy_signals_after_restart_even_on_recovery(self):
        p = self.path()
        make_engine(None, AlwaysLong(), self.limits(), p, feed=ListFeed(self.crash_bars())).run()
        recovery = bars_from_opens([100.0 + i for i in range(40)])
        eng = make_engine(None, AlwaysLong(), self.limits(), p, feed=ListFeed(self.crash_bars() + recovery))
        res = eng.run()
        self.assertEqual(res.status, "halted")
        self.assertEqual(eng.broker.position("SYNTH/USD").qty, 0)

    def test_reset_allows_trading_again(self):
        p = self.path()
        eng = make_engine(None, AlwaysLong(), self.limits(), p, feed=ListFeed(self.crash_bars()))
        eng.run()
        eng2 = make_engine(None, AlwaysLong(), self.limits(), p,
                           feed=ListFeed(self.crash_bars() + bars_from_opens([60.0] * 20)))
        eng2.risk.reset_killswitch(eng2.broker.equity())
        res = eng2.run()
        self.assertEqual(res.status, "completed")
        self.assertGreater(eng2.broker.position("SYNTH/USD").qty, 0)


class CrashResumeTests(EngineBase):
    def full_run(self, cfg, path):
        eng = engine_from_cfg(cfg, path)
        eng.run()
        return eng

    def test_crash_mid_run_then_restart_equals_uninterrupted_run(self):
        cfg = synth_cfg(max_drawdown=0.9, daily_loss_limit=0.9)
        ref = self.full_run(cfg, self.path("ref.json"))
        data = list(build_feed(cfg).bars())
        for crash_at in (150, 333, 600):
            with self.subTest(crash_at=crash_at):
                p = self.path("crash%d.json" % crash_at)
                e1 = engine_from_cfg(cfg, p, feed=ListFeed(data, crash_at=crash_at))
                with self.assertRaises(SimulatedCrash):
                    e1.run()
                e2 = engine_from_cfg(cfg, p, feed=ListFeed(data))
                e2.run()
                self.assertEqual(e2.broker.to_dict(), ref.broker.to_dict())
                self.assertEqual(e2.risk.to_dict()["peak_equity"], ref.risk.to_dict()["peak_equity"])
                ids = e2.broker.to_dict()["seen_ids"]
                self.assertEqual(len(ids), len(set(ids)))        # no duplicate order ids
                self.assertEqual(e2.broker.duplicates_ignored, 0)
                self.assertEqual(e1.bars_processed + e2.bars_processed - e1.bars_processed,
                                 e2.bars_processed)

    def test_partially_persisted_bar_is_replayed_without_duplicate_orders(self):
        """Simulates a crash where the order made it to disk but the bar marker did not."""
        cfg = synth_cfg(max_drawdown=0.9, daily_loss_limit=0.9)
        ref = self.full_run(cfg, self.path("ref.json"))
        data = list(build_feed(cfg).bars())
        p = self.path("partial.json")
        # find a bar on which an order was created
        probe = engine_from_cfg(cfg, self.path("probe.json"), feed=ListFeed(data))
        probe.run()
        order_ts = int(probe.broker.to_dict()["seen_ids"][3].rsplit("-", 2)[1])
        k = [b.ts for b in data].index(order_ts)
        e1 = engine_from_cfg(cfg, p, feed=ListFeed(data[:k + 1]))
        e1.run()
        self.assertTrue(e1.broker.has_order_prefix("tb-SYNTH/USD-%d-" % order_ts))
        with open(p) as fh:
            st = json.load(fh)
        st["engine"]["last_ts"] = data[k - 1].ts  # rewind the marker: the bar looks unprocessed
        with open(p, "w") as fh:
            json.dump(st, fh)
        e2 = engine_from_cfg(cfg, p, feed=ListFeed(data))
        e2.run()
        ids = e2.broker.to_dict()["seen_ids"]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(e2.broker.to_dict(), ref.broker.to_dict())

    def test_state_for_other_symbol_is_refused(self):
        cfg = synth_cfg()
        p = self.path()
        engine_from_cfg(cfg, p, feed=ListFeed(flat_bars(5))).run()
        cfg2 = load_config(None, {"general.symbol": "OTHER/USD"})
        with self.assertRaises(StateError):
            engine_from_cfg(cfg2, p)

    def test_corrupt_state_file_is_never_silently_overwritten(self):
        p = self.path()
        with open(p, "w") as fh:
            fh.write("{not json")
        with self.assertRaises(StateError):
            engine_from_cfg(synth_cfg(), p)
        with open(p) as fh:
            self.assertEqual(fh.read(), "{not json")

    def test_state_writes_are_atomic_no_temp_files_left(self):
        p = self.path()
        engine_from_cfg(synth_cfg(), p, feed=ListFeed(flat_bars(20))).run()
        self.assertEqual([f for f in os.listdir(self.tmp.name) if f.endswith(".tmp")], [])


class ShutdownTests(EngineBase):
    def test_graceful_stop_saves_state_and_can_resume(self):
        cfg = synth_cfg(max_drawdown=0.9, daily_loss_limit=0.9)
        data = list(build_feed(cfg).bars())
        p = self.path()
        holder = {}
        e1 = engine_from_cfg(cfg, p, feed=ListFeed(data, on_bar=lambda i, b: holder["e"].request_stop() if i == 200 else None))
        holder["e"] = e1
        r1 = e1.run()
        self.assertEqual(r1.status, "stopped")
        self.assertEqual(e1.bars_processed, 201)
        e2 = engine_from_cfg(cfg, p, feed=ListFeed(data))
        self.assertEqual(e2.bars_processed, 201)
        e2.run()
        ref = engine_from_cfg(cfg, None, feed=ListFeed(data))
        ref.run()
        self.assertEqual(e2.broker.to_dict(), ref.broker.to_dict())

    def test_heartbeat_logged(self):
        import io
        from tradingbot import logs
        buf = io.StringIO()
        logs.setup_logging(self.path("logs"), verbose=True, stream=buf)
        make_engine(flat_bars(30), ScriptStrategy({}), heartbeat_bars=10).run()
        self.assertEqual(buf.getvalue().count("heartbeat"), 3)


class VetoLoggingTests(EngineBase):
    def test_every_veto_is_logged_with_reason(self):
        import io
        from tradingbot import logs
        buf = io.StringIO()
        logs.setup_logging(self.path("logs"), verbose=True, stream=buf)
        lim = RiskLimits(allowed_symbols=["OTHER/USD"])
        eng = make_engine(flat_bars(10), AlwaysLong(), lim)
        eng.limits_ok = True
        res = eng.run()
        self.assertEqual(res.summary["risk_vetoes"], {"symbol_allowlist": 10})
        self.assertEqual(buf.getvalue().count("RISK VETO [symbol_allowlist]"), 10)
        with open(self.path("logs/tradingbot.jsonl")) as fh:
            rows = [json.loads(l) for l in fh if "risk_veto" in l]
        self.assertEqual(len(rows), 10)
        self.assertEqual(rows[0]["data"]["rule"], "symbol_allowlist")


if __name__ == "__main__":
    unittest.main()
