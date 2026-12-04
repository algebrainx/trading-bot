"""Self-contained HTML backtest report: inline CSS and inline SVG charts, no scripts, no fonts, no images and no
network requests. Every value that comes from data, config or strategies is HTML-escaped."""
from __future__ import annotations

import html
import json
import os
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import __version__
from .engine import RunResult

MAX_TRADE_ROWS = 500
MAX_POINTS = 800
CONFIG_SECTIONS = ("general", "data", "strategy", "paper", "risk")  # notify/live are irrelevant to a backtest

DISCLAIMER = ("Educational software, not financial advice. A backtest is a simulation on past or random data: it "
              "ignores many real-world costs and risks and says very little about future results. Trading can "
              "lose all of your money.")

_CSS = """
:root{--bg:#fff;--fg:#1c1f26;--muted:#5b6270;--line:#d9dde4;--card:#f6f7f9;--eq:#2b6cb0;--bh:#8a6d1d;--dd:#b83232;
--warn-bg:#fff4d6;--warn-fg:#5b4300}
@media (prefers-color-scheme:dark){:root{--bg:#14171c;--fg:#e6e8ec;--muted:#9aa3b2;--line:#303641;--card:#1d222a;
--eq:#6aa8f0;--bh:#d4b25a;--dd:#f07a7a;--warn-bg:#3a3010;--warn-fg:#f3e3a5}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.5 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
main{max-width:980px;margin:0 auto;padding:16px}
h1{font-size:1.5rem;margin:.2rem 0}h2{font-size:1.1rem;margin:1.8rem 0 .6rem}
.badge{display:inline-block;padding:2px 10px;border-radius:999px;font-weight:700;font-size:.8rem;
background:var(--warn-bg);color:var(--warn-fg);border:1px solid var(--warn-fg)}
.warn{background:var(--warn-bg);color:var(--warn-fg);padding:10px 14px;border-radius:8px;margin:12px 0}
.muted{color:var(--muted)}
table{border-collapse:collapse;width:100%}
th,td{text-align:left;padding:4px 8px;border-bottom:1px solid var(--line);vertical-align:top}
td.n,th.n{text-align:right;font-variant-numeric:tabular-nums}
.scroll{overflow-x:auto}
pre{background:var(--card);padding:12px;border-radius:8px;overflow-x:auto;font-size:.82rem}
svg{width:100%;height:auto;display:block}
.axis{stroke:var(--line);stroke-width:1}.grid{stroke:var(--line);stroke-width:1;stroke-dasharray:2 4}
.tick{fill:var(--muted);font-size:11px}
.l-eq{fill:none;stroke:var(--eq);stroke-width:1.8}.l-bh{fill:none;stroke:var(--bh);stroke-width:1.4;stroke-dasharray:5 3}
.a-dd{fill:var(--dd);fill-opacity:.25;stroke:none}.l-dd{fill:none;stroke:var(--dd);stroke-width:1.4}
.legend{font-size:.85rem;color:var(--muted)}.legend b{font-weight:600}
"""


def esc(v: Any) -> str:
    return html.escape(str(v), quote=True)


def _fmt_ts(ts: int) -> str:
    return datetime.fromtimestamp(int(ts), tz=timezone.utc).strftime("%Y-%m-%d %H:%M")


def _fmt_day(ts: float) -> str:
    return datetime.fromtimestamp(int(ts), tz=timezone.utc).strftime("%Y-%m-%d")


def _num(v: float, digits: int = 2) -> str:
    return ("%%.%df" % digits) % v


def data_kind(summary: Dict[str, Any]) -> str:
    label = str(summary.get("data", ""))
    if summary.get("synthetic_data"):
        return "SYNTHETIC"
    if label.startswith("CSV:"):
        return "CSV"
    return (label.split(":")[0] or "DATA").upper()


def _downsample(xs: Sequence[float], ys: Sequence[float]) -> Tuple[List[float], List[float]]:
    n = len(xs)
    if n <= MAX_POINTS:
        return list(xs), list(ys)
    idx = sorted({int(i * (n - 1) / (MAX_POINTS - 1)) for i in range(MAX_POINTS)})
    return [xs[i] for i in idx], [ys[i] for i in idx]


def _nice_ticks(lo: float, hi: float, count: int = 5) -> List[float]:
    if hi <= lo:
        return [lo]
    return [lo + (hi - lo) * i / (count - 1) for i in range(count)]


def line_chart(xs: Sequence[float], series: List[Tuple[str, Sequence[float]]], *, title: str, y_label: str,
               area: bool = False, y_range: Optional[Tuple[float, float]] = None, y_digits: int = 0,
               y_suffix: str = "", width: int = 900, height: int = 280) -> str:
    """Inline SVG line/area chart. ``series`` = [(css class, values)]. Returns a ``<svg>`` string (no xmlns needed
    because it is embedded in HTML)."""
    ml, mr, mt, mb = 64, 14, 26, 28
    pw, ph = width - ml - mr, height - mt - mb
    if len(xs) < 2:
        return ('<svg viewBox="0 0 %d 60" role="img" aria-label="%s"><text x="10" y="35" class="tick">'
                'not enough data for a chart</text></svg>' % (width, esc(title)))
    all_vals = [v for _, vals in series for v in vals]
    lo, hi = (y_range if y_range else (min(all_vals), max(all_vals)))
    if hi - lo < 1e-12:
        lo, hi = lo - 1.0, hi + 1.0
    else:
        pad = 0.05 * (hi - lo)
        lo, hi = (lo, hi) if y_range else (lo - pad, hi + pad)
    x0, x1 = xs[0], xs[-1]
    sx = lambda x: ml + (x - x0) / (x1 - x0) * pw if x1 > x0 else ml  # noqa: E731
    sy = lambda y: mt + (hi - y) / (hi - lo) * ph  # noqa: E731
    out = ['<svg viewBox="0 0 %d %d" role="img" aria-label="%s">' % (width, height, esc(title)),
           "<title>%s</title>" % esc(title)]
    for t in _nice_ticks(lo, hi):
        y = sy(t)
        out.append('<line class="grid" x1="%d" x2="%d" y1="%.1f" y2="%.1f"/>' % (ml, width - mr, y, y))
        out.append('<text class="tick" x="%d" y="%.1f" text-anchor="end">%s%s</text>' % (
            ml - 6, y + 4, _num(t, y_digits), esc(y_suffix)))
    for t in _nice_ticks(x0, x1):
        x = sx(t)
        anchor = "start" if t == x0 else ("end" if t == x1 else "middle")
        out.append('<text class="tick" x="%.1f" y="%d" text-anchor="%s">%s</text>' % (
            x, height - 8, anchor, _fmt_day(t)))
    out.append('<line class="axis" x1="%d" x2="%d" y1="%d" y2="%d"/>' % (ml, width - mr, mt + ph, mt + ph))
    out.append('<text class="tick" x="%d" y="%d">%s</text>' % (ml, 12, esc(y_label)))
    for cls, vals in series:
        px, py = _downsample(xs, vals)
        pts = " ".join("%.1f,%.1f" % (sx(x), sy(y)) for x, y in zip(px, py))
        if area:
            base = sy(min(max(0.0, lo), hi))
            out.append('<polygon class="%s" points="%.1f,%.1f %s %.1f,%.1f"/>' % (
                cls, sx(px[0]), base, pts, sx(px[-1]), base))
            out.append('<polyline class="l-dd" points="%s"/>' % pts)
        else:
            out.append('<polyline class="%s" points="%s"/>' % (cls, pts))
    out.append("</svg>")
    return "".join(out)


def _metrics_rows(res: RunResult) -> List[Tuple[str, str]]:
    s = res.summary
    sharpe = s.get("sharpe_annualized")
    vetoes = s.get("risk_vetoes") or {}
    return [
        ("Strategy", "%s %s" % (s["strategy"], json.dumps(s["params"], sort_keys=True))),
        ("Status", res.status),
        ("Bars", str(s["bars"])),
        ("Initial equity", _num(s["initial_equity"])),
        ("Final equity", _num(s["final_equity"])),
        ("Total return", "%+.2f %%" % s["total_return_pct"]),
        ("Buy & hold (same data)", "%+.2f %%" % s["buy_and_hold_return_pct"]),
        ("Max drawdown", "%.2f %%" % s["max_drawdown_pct"]),
        ("Sharpe (annualized)", _num(sharpe) if sharpe is not None else "n/a"),
        ("Fills / closing fills", "%d / %d" % (s["fills"], s["closing_fills"])),
        ("Win rate (closing fills)", "%.1f %%" % s["win_rate_pct"]),
        ("Fees paid", _num(s["fees_paid"])),
        ("Rejected orders", str(s["rejected_orders"])),
        ("Risk vetoes", json.dumps(vetoes, sort_keys=True) if vetoes else "none"),
        ("Kill switch", ("TRIPPED: " + s["kill_reason"]) if s["kill_switch"] else "not tripped"),
    ]


def render_report(res: RunResult, config: Dict[str, Any], generated_at: Optional[datetime] = None) -> str:
    """Return the report as one HTML string. ``config`` is ``Config.as_dict()``."""
    s = res.summary
    kind = data_kind(s)
    seed = config.get("data", {}).get("seed") if kind == "SYNTHETIC" else None
    now = generated_at or datetime.now(timezone.utc)
    rows = res.equity_rows
    xs = [float(r["ts"]) for r in rows]
    equity = [r["equity"] for r in rows]
    first_close = rows[0]["close"] if rows else 0.0
    bh = [(r["close"] / first_close) * equity[0] for r in rows] if rows and first_close > 0 else []
    dd = [-100.0 * r["drawdown"] for r in rows]
    parts: List[str] = []
    add = parts.append
    add("<!doctype html>\n<html lang=\"en\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        "<title>tradingbot backtest report</title><style>%s</style></head><body><main>" % _CSS)
    add("<h1>Backtest report <span class=\"badge\">%s DATA</span></h1>" % esc(kind))
    add("<p class=\"muted\">%s | strategy <b>%s</b> | tradingbot %s | generated %s UTC</p>" % (
        esc(s.get("data", "")), esc(s["strategy"]), esc(__version__), esc(now.strftime("%Y-%m-%d %H:%M"))))
    if kind == "SYNTHETIC":
        add("<div class=\"warn\"><b>Synthetic data.</b> These prices are random numbers, not a market. "
            "The results below mean nothing about real trading.</div>")
    add("<div class=\"warn\"><b>Disclaimer.</b> %s</div>" % esc(DISCLAIMER))
    add("<h2>Metrics</h2><div class=\"scroll\"><table><tbody>")
    for k, v in _metrics_rows(res):
        add("<tr><th scope=\"row\">%s</th><td>%s</td></tr>" % (esc(k), esc(v)))
    add("<tr><th scope=\"row\">Data</th><td>%s (%s)</td></tr>" % (esc(s.get("data", "")), esc(kind)))
    add("<tr><th scope=\"row\">Seed</th><td>%s</td></tr>" % (esc(seed) if seed is not None else "n/a (not synthetic)"))
    add("</tbody></table></div>")
    add("<h2>Equity</h2>")
    series = [("l-eq", equity)] + ([("l-bh", bh)] if bh else [])
    add(line_chart(xs, series, title="Equity curve", y_label="equity", y_digits=0))
    add("<p class=\"legend\"><b style=\"color:var(--eq)\">&#9473;</b> strategy equity &nbsp; "
        "<b style=\"color:var(--bh)\">&#9548;</b> buy &amp; hold of the same data</p>")
    add("<h2>Drawdown</h2>")
    worst = min(dd) if dd else 0.0
    add(line_chart(xs, [("a-dd", dd)], title="Drawdown from peak equity", y_label="drawdown %", area=True,
                   y_range=(min(worst * 1.1, -1.0), 0.0), y_digits=1, y_suffix=" %"))
    shown = res.trades[:MAX_TRADE_ROWS]
    add("<h2>Trades (%d fills)</h2>" % len(res.trades))
    if len(res.trades) > len(shown):
        add("<p class=\"muted\">Showing the first %d of %d fills; the full list is in trades.csv.</p>" % (
            len(shown), len(res.trades)))
    if shown:
        add("<div class=\"scroll\"><table><thead><tr><th>Time (UTC)</th><th>Side</th><th class=\"n\">Qty</th>"
            "<th class=\"n\">Price</th><th class=\"n\">Fee</th><th class=\"n\">Realized</th>"
            "<th class=\"n\">Net PnL</th><th>Reason</th></tr></thead><tbody>")
        for t in shown:
            add("<tr><td>%s</td><td>%s</td><td class=\"n\">%s</td><td class=\"n\">%s</td><td class=\"n\">%s</td>"
                "<td class=\"n\">%s</td><td class=\"n\">%s</td><td>%s</td></tr>" % (
                    esc(_fmt_ts(t["ts"])), esc(t["side"]), esc(_num(t["qty"], 6)), esc(_num(t["price"], 4)),
                    esc(_num(t["fee"], 4)), esc(_num(t["realized"], 2)), esc(_num(t["net_pnl"], 2)),
                    esc(t.get("reason", ""))))
        add("</tbody></table></div>")
    else:
        add("<p class=\"muted\">No trades were made.</p>")
    cfg_view = {k: config[k] for k in CONFIG_SECTIONS if k in config}
    add("<h2>Configuration</h2><pre>%s</pre>" % esc(json.dumps(cfg_view, indent=2, sort_keys=True)))
    add("<p class=\"muted\">Same data + same configuration + same seed reproduce this report exactly. "
        "No result here is a performance claim.</p>")
    add("</main></body></html>\n")
    return "".join(parts)


def write_report(path: str, res: RunResult, config: Dict[str, Any]) -> str:
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(render_report(res, config))
    return path
