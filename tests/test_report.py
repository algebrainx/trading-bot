"""HTML backtest report: content, HTML escaping, self-containedness (no external requests)."""
import contextlib
import io
import os
import re
import tempfile
import unittest
from datetime import datetime, timezone
from html.parser import HTMLParser

from tests.helpers import close_logging, quiet_logging
from tradingbot import cli, report
from tradingbot.app import build_engine, build_feed, build_paper_broker
from tradingbot.config import load_config
from tradingbot.engine import RunResult

VOID = {"meta", "br", "hr", "img", "input", "link", "line", "polyline", "polygon"}  # tags without end tag here
FIXED_TIME = datetime(2030, 1, 2, 3, 4, tzinfo=timezone.utc)


def run_backtest(**overrides):
    ov = {"data.bars": 600, "data.seed": 42}
    ov.update(overrides)
    cfg = load_config(None, ov)
    eng = build_engine(cfg, "backtest", build_feed(cfg), build_paper_broker(cfg), None, close_at_end=True, env={})
    return eng.run(), cfg


class Collector(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tags, self.attrs, self.stack, self.errors = [], [], [], []

    def handle_starttag(self, tag, attrs):
        self.tags.append(tag)
        self.attrs.extend((tag, k, v) for k, v in attrs)
        if tag not in VOID:
            self.stack.append(tag)

    def handle_startendtag(self, tag, attrs):  # <line .../>: never pushed on the stack
        self.tags.append(tag)
        self.attrs.extend((tag, k, v) for k, v in attrs)

    def handle_endtag(self, tag):
        if not self.stack or self.stack[-1] != tag:
            self.errors.append("unbalanced </%s> (open: %s)" % (tag, self.stack[-3:]))
        else:
            self.stack.pop()


def parse(doc):
    c = Collector()
    c.feed(doc)
    c.close()
    return c


def evil_result():
    rows = [{"ts": 1704067200 + i * 3600, "close": 100.0 + i, "equity": 10000.0 + i * 10, "cash": 1.0,
             "position_qty": 1.0, "drawdown": 0.0} for i in range(5)]
    trades = [{"ts": 1704067200, "order_id": "x", "side": "buy", "qty": 1.0, "price": 100.0, "fee": 0.1,
               "realized": 0.0, "net_pnl": -0.1, "reason": "<script>alert('x')</script> & \"quoted\""}]
    summary = {"data": "CSV:<b>evil</b>.csv", "synthetic_data": False, "strategy": "<img src=x onerror=alert(1)>",
               "params": {"k": "<i>"}, "bars": 5, "initial_equity": 10000.0, "final_equity": 10040.0,
               "total_return_pct": 0.4, "buy_and_hold_return_pct": 4.0, "max_drawdown_pct": 0.0,
               "sharpe_annualized": None, "fills": 1, "closing_fills": 0, "win_rate_pct": 0.0, "fees_paid": 0.1,
               "rejected_orders": 0, "risk_vetoes": {"<veto>": 2}, "kill_switch": True,
               "kill_reason": "<script>boom</script>"}
    return RunResult("halted", 5, summary, trades, rows)


class ReportContentTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        quiet_logging()
        cls.res, cls.cfg = run_backtest()
        close_logging()
        cls.doc = report.render_report(cls.res, cls.cfg.as_dict(), FIXED_TIME)

    def test_is_one_well_formed_html_document(self):
        self.assertTrue(self.doc.startswith("<!doctype html>"))
        c = parse(self.doc)
        self.assertEqual(c.errors, [])
        self.assertEqual(c.stack, [])
        self.assertEqual(c.tags.count("svg"), 2)  # equity + drawdown

    def test_labels_synthetic_data_and_seed(self):
        self.assertIn("SYNTHETIC DATA", self.doc)
        self.assertIn("SYNTHETIC(seed=42)", self.doc)
        self.assertRegex(self.doc, r"<th scope=\"row\">Seed</th><td>42</td>")
        self.assertIn("random numbers, not a market", self.doc)

    def test_disclaimer_present(self):
        self.assertIn("not financial advice", self.doc)
        self.assertIn("No result here is a performance claim", self.doc)

    def test_metrics_match_the_summary(self):
        s = self.res.summary
        self.assertIn("%.2f" % s["final_equity"], self.doc)
        self.assertIn("%+.2f %%" % s["total_return_pct"], self.doc)
        self.assertIn("%.2f %%" % s["max_drawdown_pct"], self.doc)
        self.assertIn("%d / %d" % (s["fills"], s["closing_fills"]), self.doc)
        self.assertIn(s["strategy"], self.doc)

    def test_trade_table_has_one_row_per_fill(self):
        n = len(self.res.trades)
        self.assertGreater(n, 0)
        body = self.doc.split("<h2>Trades")[1].split("<h2>Configuration")[0]
        self.assertEqual(body.count("<tr>"), n + 1)  # header row + one per fill
        sides = re.findall(r"<td>(buy|sell)</td>", body)
        self.assertEqual(len(sides), n)

    def test_config_is_shown_without_notify_or_live_sections(self):
        pre = self.doc.split("<h2>Configuration</h2><pre>")[1].split("</pre>")[0]
        self.assertIn("&quot;max_drawdown&quot;: 0.15", pre)
        self.assertIn("&quot;seed&quot;: 42", pre)
        self.assertNotIn("telegram", pre)
        self.assertNotIn("&quot;live&quot;", pre)

    def test_deterministic(self):
        again = report.render_report(self.res, self.cfg.as_dict(), FIXED_TIME)
        self.assertEqual(again, self.doc)

    def test_charts_are_inline_svg_with_bounded_size(self):
        self.assertGreater(len(self.res.equity_rows), 500)
        for m in re.finditer(r'<polyline class="[^"]+" points="([^"]+)"', self.doc):
            self.assertLessEqual(len(m.group(1).split()), report.MAX_POINTS)
        self.assertLess(len(self.doc), 400000)

    def test_csv_data_is_labelled_csv_and_has_no_seed(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "my.csv")
            code = cli.main(["sample-data", "--out", path, "--bars", "300", "--seed", "3"], out=io.StringIO())
            self.assertEqual(code, 0)
            res, cfg = run_backtest(**{"data.source": "csv", "data.csv_path": path, "data.bars": 300})
            close_logging()
        doc = report.render_report(res, cfg.as_dict(), FIXED_TIME)
        self.assertIn("CSV DATA", doc)
        self.assertIn("CSV:my.csv", doc)
        self.assertNotIn("SYNTHETIC DATA", doc)
        self.assertIn("n/a (not synthetic)", doc)


class ReportSafetyTests(unittest.TestCase):
    def test_all_untrusted_values_are_escaped(self):
        cfg = {"general": {"symbol": "<x>&"}, "data": {"seed": 1}, "risk": {"allowed_symbols": ["</pre><script>"]}}
        doc = report.render_report(evil_result(), cfg, FIXED_TIME)
        for raw in ("<script", "<img", "<b>evil", "<i>", "<veto>", "onerror=alert(1)>", "</pre><script>"):
            self.assertNotIn(raw, doc, raw)
        for escaped in ("&lt;script&gt;alert(&#x27;x&#x27;)&lt;/script&gt; &amp; &quot;quoted&quot;",
                        "&lt;img src=x onerror=alert(1)&gt;", "CSV:&lt;b&gt;evil&lt;/b&gt;.csv",
                        "&lt;script&gt;boom&lt;/script&gt;"):
            self.assertIn(escaped, doc)
        c = parse(doc)
        self.assertEqual(c.errors, [])
        self.assertNotIn("script", c.tags)
        self.assertNotIn("img", c.tags)

    def test_no_external_requests_possible(self):
        res, cfg = run_backtest(**{"strategy.name": "rsi_reversion"})
        close_logging()
        for doc in (report.render_report(res, cfg.as_dict(), FIXED_TIME),
                    report.render_report(evil_result(), {}, FIXED_TIME)):
            self.assertNotRegex(doc, r"(?i)https?:|ftp:|//[a-z0-9.-]+\.[a-z]{2,}|@import|url\(|xmlns")
            c = parse(doc)
            for tag, key, value in c.attrs:
                self.assertNotIn(key, ("src", "href", "srcset", "action", "data", "poster", "xlink:href"),
                                 "%s %s=%s" % (tag, key, value))
                self.assertFalse(key.startswith("on"), "event handler %s on <%s>" % (key, tag))
            for tag in ("script", "link", "iframe", "img", "object", "embed", "form", "video", "audio", "base"):
                self.assertNotIn(tag, c.tags)

    def test_trade_rows_are_capped(self):
        r = evil_result()
        r.trades = [dict(r.trades[0], ts=1704067200 + i) for i in range(report.MAX_TRADE_ROWS + 25)]
        doc = report.render_report(r, {}, FIXED_TIME)
        self.assertEqual(len(re.findall(r"<td>buy</td>", doc)), report.MAX_TRADE_ROWS)
        self.assertIn("Showing the first %d of %d fills" % (report.MAX_TRADE_ROWS, report.MAX_TRADE_ROWS + 25), doc)

    def test_empty_and_tiny_runs_do_not_crash(self):
        r = evil_result()
        for rows, trades in (([], []), (r.equity_rows[:1], [])):
            empty = RunResult("completed", len(rows), r.summary, trades, rows)
            doc = report.render_report(empty, {}, FIXED_TIME)
            self.assertIn("not enough data for a chart", doc)
            self.assertIn("No trades were made", doc)
            self.assertEqual(parse(doc).errors, [])

    def test_flat_equity_curve(self):
        r = evil_result()
        r.equity_rows = [dict(row, equity=10000.0, close=100.0) for row in r.equity_rows]
        doc = report.render_report(r, {}, FIXED_TIME)
        self.assertEqual(parse(doc).errors, [])
        self.assertNotIn("nan", doc.lower().replace("financial", ""))


class ReportCliTests(unittest.TestCase):
    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stderr(err):
            code = cli.main(list(argv), env={}, out=out)
        close_logging()
        return code, out.getvalue(), err.getvalue()

    def test_backtest_report_flag_writes_file(self):
        with tempfile.TemporaryDirectory() as d:
            target = os.path.join(d, "nested", "dir", "report.html")
            code, out, err = self.run_cli("backtest", "--quiet", "--bars", "300", "--out", os.path.join(d, "o"),
                                          "--report", target)
            self.assertEqual(code, 0, err)
            self.assertIn("report.html", out)
            with open(target, encoding="utf-8") as fh:
                doc = fh.read()
            self.assertIn("SYNTHETIC DATA", doc)
            self.assertNotIn("\r", doc)

    def test_no_report_by_default(self):
        with tempfile.TemporaryDirectory() as d:
            code, out, _ = self.run_cli("backtest", "--quiet", "--bars", "200", "--out", os.path.join(d, "o"))
            self.assertEqual(code, 0)
            self.assertNotIn("HTML report", out)
            self.assertFalse([f for f in os.listdir(os.path.join(d, "o")) if f.endswith(".html")])

    def test_report_path_that_is_a_directory_is_an_error(self):
        with tempfile.TemporaryDirectory() as d:
            code, _, err = self.run_cli("backtest", "--quiet", "--bars", "200", "--out", os.path.join(d, "o"),
                                        "--report", d)
            self.assertEqual(code, 1)
            self.assertIn("directory", err)


if __name__ == "__main__":
    unittest.main()
