import contextlib
import io
import json
import os
import tempfile
import unittest

from tests.helpers import close_logging
from tradingbot import cli


class CliBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(close_logging)

    def p(self, name):
        return os.path.join(self.tmp.name, name)

    def run_cli(self, *argv, input_text="", env=None):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stderr(err):
            code = cli.main(list(argv), env=env or {}, out=out, input_fn=lambda prompt: input_text)
        close_logging()
        return code, out.getvalue(), err.getvalue()


class CliTests(CliBase):
    def test_strategies_lists_all(self):
        code, out, _ = self.run_cli("strategies")
        self.assertEqual(code, 0)
        for n in ("sma_cross", "rsi_reversion", "donchian_breakout", "grid_dca",
                  "bollinger_meanrev", "macd_momentum"):
            self.assertIn(n, out)

    def test_sample_data_then_backtest_from_csv(self):
        csv_path = self.p("s.csv")
        code, out, _ = self.run_cli("sample-data", "--out", csv_path, "--bars", "500", "--seed", "3")
        self.assertEqual(code, 0)
        self.assertIn("SYNTHETIC", out)
        code, out, _ = self.run_cli("backtest", "--csv", csv_path, "--out", self.p("o"), "--quiet")
        self.assertEqual(code, 0, out)
        for f in ("trades.csv", "equity.csv", "summary.json"):
            self.assertTrue(os.path.isfile(self.p("o/" + f)))
        self.assertIn("total return", out)

    def test_backtest_is_reproducible(self):
        a = self.run_cli("backtest", "--bars", "400", "--seed", "9", "--out", self.p("a"), "--quiet")[1]
        b = self.run_cli("backtest", "--bars", "400", "--seed", "9", "--out", self.p("b"), "--quiet")[1]
        strip = lambda s: "\n".join(l for l in s.splitlines() if "wrote" not in l)
        self.assertEqual(strip(a), strip(b))
        with open(self.p("a/trades.csv")) as fa, open(self.p("b/trades.csv")) as fb:
            self.assertEqual(fa.read(), fb.read())

    def test_overrides_reach_the_risk_manager(self):
        _, out, _ = self.run_cli("backtest", "--bars", "600", "--seed", "4", "--out", self.p("o"), "--quiet",
                                 "--max-position", "0.05", "--max-drawdown", "0.5")
        with open(self.p("o/summary.json")) as fh:
            s = json.load(fh)
        with open(self.p("o/equity.csv")) as fh:
            rows = [l.split(",") for l in fh.read().splitlines()[1:]]
        # exposure never exceeds 5 % of equity (+ a little drift from price moves between rebalances)
        worst = max(abs(float(r[4])) * float(r[1]) / float(r[2]) for r in rows)
        self.assertLess(worst, 0.12)

    def test_bad_config_exits_1_with_message(self):
        code, out, err = self.run_cli("backtest", "--max-position", "7", "--out", self.p("o"))
        self.assertEqual(code, 1)
        self.assertIn("risk.max_position_fraction", err)
        code, _, err = self.run_cli("backtest", "--strategy", "nope", "--out", self.p("o"))
        self.assertEqual(code, 1)
        code, _, err = self.run_cli("backtest", "--param", "oops", "--out", self.p("o"))
        self.assertEqual(code, 1)
        code, _, err = self.run_cli("backtest", "--csv", self.p("missing.csv"), "--out", self.p("o"))
        self.assertEqual(code, 1)
        self.assertIn("not found", err)

    def test_param_override(self):
        _, out, _ = self.run_cli("backtest", "--bars", "300", "--param", "fast=5", "--param", "slow=20",
                                 "--out", self.p("o"), "--quiet")
        self.assertIn('"fast": 5', out)

    def test_paper_status_and_resume(self):
        st = self.p("state/s.json")
        base = ["--state", st, "--bars", "300", "--seed", "2", "--quiet"]
        code, out, _ = self.run_cli("paper", "--max-bars", "100", *base)
        self.assertEqual(code, 0, out)
        self.assertIn("PAPER TRADING", out)
        code, status1, _ = self.run_cli("status", "--state", st, "--json")
        s1 = json.loads(status1)
        self.assertEqual(s1["bars_processed"], 100)
        code, out, _ = self.run_cli("paper", *base)
        s2 = json.loads(self.run_cli("status", "--state", st, "--json")[1])
        self.assertEqual(s2["bars_processed"], 300)
        self.assertEqual(s2["symbol"], "SYNTH/USD")
        code, text, _ = self.run_cli("status", "--state", st)
        self.assertIn("kill_switch", text)

    def test_status_without_state(self):
        code, out, _ = self.run_cli("status", "--state", self.p("none.json"))
        self.assertEqual(code, 0)
        self.assertIn("No state file", out)

    def test_kill_switch_exit_code_and_reset_flow(self):
        st = self.p("k.json")
        base = ["--state", st, "--bars", "900", "--seed", "42", "--quiet", "--max-drawdown", "0.05",
                "--daily-loss-limit", "0.04"]
        code, out, _ = self.run_cli("paper", *base)
        self.assertEqual(code, cli.EXIT_HALTED, out)
        self.assertIn("reset-killswitch", out)
        s = json.loads(self.run_cli("status", "--state", st, "--json")[1])
        self.assertTrue(s["kill_switch"]["tripped"])
        self.assertEqual(s["positions"], {})
        fills = s["fees_paid"]
        # restarting stays halted and trades nothing
        code, out, _ = self.run_cli("paper", *base)
        self.assertEqual(code, cli.EXIT_HALTED)
        self.assertEqual(json.loads(self.run_cli("status", "--state", st, "--json")[1])["fees_paid"], fills)
        # reset needs confirmation
        code, out, _ = self.run_cli("reset-killswitch", "--state", st, input_text="no")
        self.assertEqual(code, cli.EXIT_REFUSED)
        self.assertTrue(json.loads(self.run_cli("status", "--state", st, "--json")[1])["kill_switch"]["tripped"])
        code, out, _ = self.run_cli("reset-killswitch", "--state", st, input_text="RESET")
        self.assertEqual(code, 0, out)
        self.assertFalse(json.loads(self.run_cli("status", "--state", st, "--json")[1])["kill_switch"]["tripped"])
        code, out, _ = self.run_cli("reset-killswitch", "--state", st, "--yes")
        self.assertIn("not tripped", out)

    def test_no_command_prints_help(self):
        code, out, _ = self.run_cli()
        self.assertEqual(code, cli.EXIT_ERROR)
        self.assertIn("backtest", out)

    def test_live_requires_gates_by_default(self):
        code, out, _ = self.run_cli("live")
        self.assertEqual(code, cli.EXIT_REFUSED)
        self.assertIn("REFUSING TO START", out)
        self.assertIn("EXPERIMENTAL", out)


if __name__ == "__main__":
    unittest.main()
