"""Parameter sweep: grid parsing, hard cap, in-sample / out-of-sample split correctness, ranking, CLI."""
import contextlib
import io
import json
import os
import tempfile
import unittest

from tests.helpers import close_logging, quiet_logging
from tradingbot import cli, sweep
from tradingbot.app import build_engine, build_paper_broker
from tradingbot.config import load_config
from tradingbot.feeds import SyntheticFeed
from tradingbot.models import Bar
from tradingbot.sweep import SweepError, parse_grid


class ParseGridTests(unittest.TestCase):
    def test_ranges_include_the_stop_value(self):
        self.assertEqual(parse_grid("fast=5:20:5,slow=20:60:10"),
                         {"fast": [5, 10, 15, 20], "slow": [20, 30, 40, 50, 60]})

    def test_range_whose_stop_is_not_on_the_step_stops_before_it(self):
        self.assertEqual(parse_grid("a=1:10:4")["a"], [1, 5, 9])

    def test_single_value_range_and_single_value(self):
        self.assertEqual(parse_grid("a=7:7:1")["a"], [7])
        self.assertEqual(parse_grid("a=7")["a"], [7])

    def test_float_ranges_are_free_of_binary_noise(self):
        self.assertEqual(parse_grid("g=0.01:0.05:0.01")["g"], [0.01, 0.02, 0.03, 0.04, 0.05])
        self.assertEqual(parse_grid("g=0.1:0.3:0.1")["g"], [0.1, 0.2, 0.3])
        self.assertEqual(parse_grid("g=1:2:0.5")["g"], [1.0, 1.5, 2.0])
        self.assertEqual(parse_grid("g=1e-2:3e-2:1e-2")["g"], [0.01, 0.02, 0.03])

    def test_integers_stay_integers(self):
        v = parse_grid("a=2:6:2")["a"]
        self.assertTrue(all(type(x) is int for x in v))

    def test_value_lists_and_booleans(self):
        g = parse_grid("short=true|false, k = 1.5 | 2 | 2.5")
        self.assertEqual(g, {"short": [True, False], "k": [1.5, 2, 2.5]})
        self.assertIs(g["short"][0], True)

    def test_whitespace_and_order_are_kept(self):
        self.assertEqual(list(parse_grid(" slow = 1:2:1 ,fast=3 ")), ["slow", "fast"])

    def test_negative_numbers(self):
        self.assertEqual(parse_grid("a=-2:2:2")["a"], [-2, 0, 2])

    def test_malformed_specs_are_rejected_with_a_message(self):
        cases = [("", "empty"), ("   ", "empty"), ("fast", "name=values"), ("=5", "name=values"),
                 ("fast=", "no values"), ("fast=5:20", "start:stop:step"), ("fast=5:20:5:1", "start:stop:step"),
                 ("fast=5:20:0", "step must be > 0"), ("fast=5:20:-5", "step must be > 0"),
                 ("fast=20:5:5", "below start"), ("fast=a:b:c", "not a number"), ("fast=1,,slow=2", "empty entry"),
                 ("fast=1,", "empty entry"), ("fast=1,fast=2", "given twice"), ("fast=1|1", "duplicate"),
                 ("9x=1", "valid parameter name"), ("fa st=1", "valid parameter name"),
                 ("fast=nan", "not a number"), ("fast=inf", "not a number"), ("fast=1:inf:1", "not a number"),
                 ("fast=true:false:1", "needs numbers"), ("fast=1|", "not a number"), ("fast=0x10", "not a number")]
        for text, needle in cases:
            with self.subTest(text):
                with self.assertRaises(SweepError) as cm:
                    parse_grid(text)
                self.assertIn(needle, str(cm.exception))

    def test_none_is_rejected(self):
        with self.assertRaises(SweepError):
            parse_grid(None)

    def test_hard_cap_on_total_combinations(self):
        self.assertEqual(sweep.MAX_GRID_SIZE, 200)
        ok = parse_grid("a=1:20:1,b=1:10:1")  # exactly 200
        self.assertEqual(sweep.grid_size(ok), 200)
        with self.assertRaises(SweepError) as cm:
            parse_grid("a=1:21:1,b=1:10:1")  # 210
        self.assertIn("hard cap is 200", str(cm.exception))

    def test_cap_applies_to_a_single_huge_range_without_expanding_it(self):
        for spec in ("a=1:1000000000:1", "a=0:1:1e-300", "a=0:1e308:1"):
            with self.subTest(spec):
                with self.assertRaises(SweepError) as cm:
                    parse_grid(spec)
                self.assertIn("capped at 200", str(cm.exception))

    def test_cap_counts_the_product_of_lists_too(self):
        values = "|".join(str(i) for i in range(15))
        with self.assertRaises(SweepError):
            parse_grid("a=%s,b=%s" % (values, values))  # 225

    def test_combinations_order_is_deterministic(self):
        g = parse_grid("a=1|2,b=10|20")
        self.assertEqual(list(sweep.combinations(g)),
                         [{"a": 1, "b": 10}, {"a": 1, "b": 20}, {"a": 2, "b": 10}, {"a": 2, "b": 20}])


class SplitTests(unittest.TestCase):
    def test_split_index(self):
        self.assertEqual(sweep.split_index(100, 0.7), 70)
        self.assertEqual(sweep.split_index(1000, 0.5), 500)
        self.assertEqual(sweep.split_index(100, 0.3), 30)

    def test_bad_fractions(self):
        for f in (0, 0.0, 1, 1.0, -0.2, 1.5, float("nan"), True, "0.7", None):
            with self.subTest(f):
                with self.assertRaises(SweepError):
                    sweep.split_index(1000, f)

    def test_each_side_needs_enough_bars(self):
        with self.assertRaises(SweepError) as cm:
            sweep.split_index(100, 0.95)
        self.assertIn("not enough data", str(cm.exception))
        with self.assertRaises(SweepError):
            sweep.split_index(40, 0.5)
        sweep.split_index(60, 0.5)  # 30 / 30 is the minimum


class SweepRunBase(unittest.TestCase):
    def setUp(self):
        quiet_logging()
        self.addCleanup(close_logging)

    def cfg(self, **ov):
        return load_config(None, ov)

    def bars(self, n=500, seed=8):
        return SyntheticFeed(seed=seed, n_bars=n).generate()


class SplitCorrectnessTests(SweepRunBase):
    def test_segments_are_disjoint_and_cover_all_bars(self):
        bars = self.bars()
        r = sweep.run_sweep(self.cfg(), bars, parse_grid("fast=5|10,slow=30"), 0.7, 3600, "SYNTHETIC(seed=8)")
        sp = r["split"]
        self.assertEqual((sp["in_sample_bars"], sp["out_of_sample_bars"]), (350, 150))
        self.assertEqual(sp["in_sample_to_ts"], bars[349].ts)
        self.assertEqual(sp["out_of_sample_from_ts"], bars[350].ts)
        self.assertEqual(sp["in_sample_from_ts"], bars[0].ts)
        self.assertEqual(sp["out_of_sample_to_ts"], bars[-1].ts)
        for row in r["results"]:
            self.assertEqual(row["in_sample"]["bars"], 350)
            self.assertEqual(row["oos"]["bars"], 150)

    def test_oos_trades_only_after_the_split_and_is_trades_only_before(self):
        bars = self.bars()
        k = sweep.split_index(len(bars), 0.7)
        cfg = self.cfg(**{"strategy.params": {"fast": 5, "slow": 30}})
        for warm, seg, lo, hi in ((0, bars[:k], bars[0].ts, bars[k - 1].ts), (k, bars, bars[k].ts, bars[-1].ts)):
            feed = sweep.SliceFeed(seg, warm, "T", cfg.general.symbol, 3600)
            res = build_engine(cfg, "backtest", feed, build_paper_broker(cfg), None, close_at_end=True, env={}).run()
            self.assertGreater(len(res.trades), 0)
            for t in res.trades:
                self.assertTrue(lo <= t["ts"] <= hi + 3600, (t["ts"], lo, hi))  # end-of-data close at hi + 1 bar
            self.assertEqual(res.bars_processed, len(seg) - warm)

    def test_in_sample_results_do_not_depend_on_out_of_sample_data(self):
        bars = self.bars()
        k = sweep.split_index(len(bars), 0.7)
        altered = bars[:k] + [Bar(b.ts, 1000.0, 1010.0, 990.0, 1000.0 + (i % 5), 1.0) for i, b in enumerate(bars[k:])]
        grid = parse_grid("fast=5|10,slow=30")
        a = sweep.run_sweep(self.cfg(), bars, grid, 0.7)
        b = sweep.run_sweep(self.cfg(), altered, grid, 0.7)
        by_params = lambda r: {json.dumps(x["params"], sort_keys=True): x["in_sample"] for x in r["results"]}  # noqa: E731
        self.assertEqual(by_params(a), by_params(b))
        oos = lambda r: {json.dumps(x["params"], sort_keys=True): x["oos"] for x in r["results"]}  # noqa: E731
        self.assertNotEqual(oos(a), oos(b))  # ... while the out-of-sample part does react to its own data

    def test_oos_run_cannot_see_the_future(self):
        # changing bars after position j must not change anything the OOS run did before j
        bars = self.bars()
        k = sweep.split_index(len(bars), 0.7)
        j = k + 80
        altered = bars[:j] + [Bar(b.ts, 50.0, 55.0, 45.0, 50.0, 1.0) for b in bars[j:]]
        cfg = self.cfg(**{"strategy.params": {"fast": 5, "slow": 30}})

        def trades(seq):
            feed = sweep.SliceFeed(seq, k, "T", cfg.general.symbol, 3600)
            return build_engine(cfg, "backtest", feed, build_paper_broker(cfg), None, env={}).run().trades

        a, b = trades(bars), trades(altered)
        self.assertGreater(len([t for t in a if t["ts"] < bars[j].ts]), 0)
        self.assertEqual([t for t in a if t["ts"] <= bars[j].ts], [t for t in b if t["ts"] <= bars[j].ts])

    def test_oos_uses_in_sample_bars_as_warmup_only(self):
        from tests.helpers import ScriptStrategy
        from tradingbot.engine import Engine
        from tradingbot.risk import RiskManager
        from tradingbot.state import StateStore
        bars = self.bars(500)
        k = sweep.split_index(len(bars), 0.7)
        cfg = self.cfg()
        strat = ScriptStrategy({})
        feed = sweep.SliceFeed(bars, k, "T", cfg.general.symbol, 3600)
        Engine(cfg.general.symbol, feed, strat, build_paper_broker(cfg), RiskManager(cfg.risk_limits()),
               StateStore(None)).run()
        self.assertEqual(len(strat.seen), len(bars) - k)    # decisions only on out-of-sample bars ...
        self.assertEqual(strat.seen[0], k + 1)              # ... but with the in-sample bars as history
        self.assertEqual(strat.seen[-1], len(bars))


class RankingTests(SweepRunBase):
    def test_sorted_by_out_of_sample_sharpe_descending(self):
        r = sweep.run_sweep(self.cfg(), self.bars(), parse_grid("fast=3:15:3,slow=20:40:10"), 0.7)
        sharpes = [x["oos"]["sharpe"] for x in r["results"]]
        self.assertGreater(len(sharpes), 5)
        self.assertEqual(sharpes, sorted(sharpes, reverse=True))
        self.assertEqual([x["rank_oos"] for x in r["results"]], list(range(1, len(sharpes) + 1)))
        in_sample = [x["in_sample"]["sharpe"] for x in r["results"]]
        self.assertNotEqual(in_sample, sorted(in_sample, reverse=True))  # the in-sample order is NOT used

    def test_sort_key_puts_missing_sharpe_last_and_breaks_ties_stably(self):
        def row(s, ret, p):
            return {"params": p, "oos": {"sharpe": s, "return_pct": ret}}
        rows = [row(None, 9.0, {"a": 1}), row(1.0, 1.0, {"a": 2}), row(1.0, 2.0, {"a": 3}), row(2.0, 0.0, {"a": 4}),
                row(1.0, 2.0, {"a": 0})]
        rows.sort(key=sweep._sort_key)
        self.assertEqual([r["params"]["a"] for r in rows], [4, 0, 3, 2, 1])

    def test_invalid_combinations_are_skipped_and_reported(self):
        r = sweep.run_sweep(self.cfg(), self.bars(), parse_grid("fast=10:30:10,slow=20:40:10"), 0.7)
        self.assertEqual(r["grid_size"], 9)
        self.assertEqual(r["combinations_run"] + len(r["combinations_skipped"]), 9)
        skipped = [(s["params"]["fast"], s["params"]["slow"]) for s in r["combinations_skipped"]]
        self.assertEqual(sorted(skipped), [(20, 20), (30, 20), (30, 30)])
        self.assertIn("fast < slow", r["combinations_skipped"][0]["reason"])

    def test_everything_invalid_is_an_error(self):
        with self.assertRaises(SweepError) as cm:
            sweep.run_sweep(self.cfg(), self.bars(), parse_grid("fats=1:3:1"), 0.7)
        self.assertIn("invalid", str(cm.exception))

    def test_oversized_grid_is_refused_before_anything_runs(self):
        grid = {"a": list(range(15)), "b": list(range(15))}
        calls = []
        original = sweep.run_segment
        sweep.run_segment = lambda *a, **k: calls.append(1)
        self.addCleanup(setattr, sweep, "run_segment", original)
        with self.assertRaises(SweepError):
            sweep.run_sweep(self.cfg(), self.bars(), grid, 0.7)
        self.assertEqual(calls, [])

    def test_warning_and_best_in_sample_rank(self):
        r = sweep.run_sweep(self.cfg(), self.bars(), parse_grid("fast=5|10,slow=30|40"), 0.7)
        self.assertIn("OVERFITTING WARNING: 4 parameter combinations", r["warning"])
        self.assertTrue(1 <= r["best_in_sample"]["oos_rank"] <= 4)
        text = sweep.format_table(r)
        self.assertIn("OVERFITTING WARNING", text.replace("\n  ", " "))
        self.assertIn("OUT-OF-SAMPLE", text)
        self.assertIn("ranks #", text)

    def test_deterministic(self):
        grid = parse_grid("fast=5|10,slow=30")
        a = sweep.run_sweep(self.cfg(), self.bars(), grid, 0.7)
        b = sweep.run_sweep(self.cfg(), self.bars(), grid, 0.7)
        self.assertEqual(a, b)

    def test_result_is_json_serializable_and_has_no_nan(self):
        r = sweep.run_sweep(self.cfg(), self.bars(), parse_grid("fast=5|10,slow=30"), 0.7)
        text = json.dumps(r, allow_nan=False)
        self.assertEqual(json.loads(text)["strategy"], "sma_cross")

    def test_works_for_other_strategies(self):
        cfg = self.cfg(**{"strategy.name": "bollinger_meanrev"})
        r = sweep.run_sweep(cfg, self.bars(), parse_grid("period=10:30:10,k=1.5|2.0"), 0.6)
        self.assertEqual(r["strategy"], "bollinger_meanrev")
        self.assertEqual(r["combinations_run"], 6)


class SweepCliTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(close_logging)

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stderr(err):
            code = cli.main(list(argv), env={}, out=out)
        close_logging()
        return code, out.getvalue(), err.getvalue()

    def test_table_output(self):
        code, out, err = self.run_cli("sweep", "--strategy", "sma_cross", "--bars", "500",
                                      "--grid", "fast=5:10:5,slow=20:40:10")
        self.assertEqual(code, 0, err)
        self.assertIn("Parameter sweep: sma_cross", out)
        self.assertIn("SYNTHETIC", out)
        self.assertIn("OVERFITTING WARNING", out.replace("\n  ", " "))
        self.assertIn("350 in-sample bars, 150 out-of-sample bars", out)

    def test_json_output_is_pure_json_sorted_by_oos_sharpe(self):
        code, out, err = self.run_cli("sweep", "--bars", "500", "--grid", "fast=3:12:3,slow=20:40:10", "--json",
                                      "--split", "0.6")
        self.assertEqual(code, 0, err)
        data = json.loads(out)  # nothing but JSON on stdout (no banner)
        self.assertEqual(data["split"]["in_sample_bars"], 300)
        self.assertEqual(data["split"]["out_of_sample_bars"], 200)
        self.assertTrue(data["synthetic_data"])
        self.assertIn("OVERFITTING WARNING", data["warning"])
        sh = [r["oos"]["sharpe"] for r in data["results"]]
        self.assertEqual(sh, sorted(sh, reverse=True))
        self.assertEqual(data["grid"], {"fast": [3, 6, 9, 12], "slow": [20, 30, 40]})

    def test_fixed_params_apply_to_every_combination(self):
        code, out, err = self.run_cli("sweep", "--bars", "500", "--param", "slow=40", "--grid", "fast=5:10:5", "--json")
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertEqual(sorted(r["params"]["fast"] for r in data["results"]), [5, 10])
        self.assertTrue(all(set(r["params"]) == {"fast"} for r in data["results"]))

    def test_top_limits_rows(self):
        code, out, _ = self.run_cli("sweep", "--bars", "500", "--grid", "fast=3:15:3,slow=20:40:10", "--top", "2")
        self.assertEqual(code, 0)
        self.assertIn("more rows", out)

    def test_csv_data(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "x.csv")
            self.assertEqual(cli.main(["sample-data", "--out", path, "--bars", "400", "--seed", "5"],
                                      out=io.StringIO()), 0)
            code, out, err = self.run_cli("sweep", "--csv", path, "--grid", "fast=5|10,slow=30", "--json")
            self.assertEqual(code, 0, err)
            data = json.loads(out)
            self.assertEqual(data["data"], "CSV:x.csv")
            self.assertFalse(data["synthetic_data"])

    def test_errors_exit_1_with_a_message(self):
        cases = [(["--grid", "fast=5:20:0"], "step"), (["--grid", "a=1:1000:1"], "capped"),
                 (["--grid", "fast=5|10", "--split", "1.2"], "--split"),
                 (["--grid", "fast=5|10", "--bars", "50"], "not enough data"),
                 (["--grid", "nope=1|2"], "invalid"), (["--grid", ""], "empty")]
        for extra, needle in cases:
            with self.subTest(extra):
                code, out, err = self.run_cli("sweep", *extra)
                self.assertEqual(code, 1, out)
                self.assertIn(needle, err)

    def test_grid_is_required(self):
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                cli.main(["sweep"], out=io.StringIO())


if __name__ == "__main__":
    unittest.main()
