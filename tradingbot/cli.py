"""Command line interface: python -m tradingbot <command>."""
from __future__ import annotations

import argparse
import dataclasses
import json
import os
import signal
import sys
from typing import Any, Callable, Dict, List, Mapping, Optional

from . import __version__, logs
from .app import build_engine, build_feed, build_paper_broker
from .brokers.ccxt_broker import CcxtBroker, LiveGateError, check_gates
from .broker import BrokerError, PaperBroker
from .config import Config, ConfigError, load_config
from .engine import RunResult, write_outputs
from .feeds import FeedError, SyntheticFeed, write_csv
from .report import write_report
from .risk import RiskLimits, RiskManager
from .state import StateError, StateStore
from .sweep import DEFAULT_SPLIT, SweepError, format_table, parse_grid, run_sweep
from .strategies import StrategyError, available

EXIT_OK, EXIT_ERROR, EXIT_REFUSED, EXIT_HALTED = 0, 1, 2, 3

BANNER = ("tradingbot %s - educational software, NOT financial advice. Trading can lose all your money."
          % __version__)

LIVE_WARNING = """\
============================== LIVE TRADING WARNING ==============================
 This adapter is EXPERIMENTAL and has NOT been tested against a real exchange.
 Real orders can lose real money, quickly. Bugs, bad data, exchange outages and
 your own configuration can all cause losses. Nothing here is financial advice.
 The risk manager limits damage; it cannot prevent it.
 Mode: %s
==================================================================================
"""


def _parse_value(text: str) -> Any:
    try:
        return json.loads(text)
    except ValueError:
        return text


def add_common(p: argparse.ArgumentParser) -> None:
    p.add_argument("--config", help="path to a TOML or JSON config (see config.example.toml)")
    p.add_argument("--strategy", help="strategy name (see `strategies`)")
    p.add_argument("--param", action="append", default=[], metavar="K=V", help="strategy parameter, repeatable")
    p.add_argument("--symbol")
    p.add_argument("--timeframe")
    p.add_argument("--csv", help="replay this OHLCV CSV instead of synthetic data")
    p.add_argument("--seed", type=int, help="seed for synthetic data")
    p.add_argument("--bars", type=int, help="number of synthetic bars")
    p.add_argument("--cash", type=float, help="initial paper cash")
    p.add_argument("--fee-bps", type=float)
    p.add_argument("--slippage-bps", type=float)
    p.add_argument("--max-position", type=float, help="max position as a fraction of equity (0.25 = 25%%)")
    p.add_argument("--max-order-notional", type=float)
    p.add_argument("--stop-loss", type=float)
    p.add_argument("--take-profit", type=float)
    p.add_argument("--daily-loss-limit", type=float)
    p.add_argument("--max-drawdown", type=float, help="kill-switch drawdown fraction")
    p.add_argument("--allow-short", action="store_true", default=None)
    p.add_argument("--sizing-mode", choices=["fraction", "atr"], help="position sizing: fixed fraction or ATR risk-based")
    p.add_argument("--risk-per-trade", type=float, help="atr sizing: fraction of equity risked per trade (0.01 = 1%%)")
    p.add_argument("--loss-streak-limit", type=int, help="pause entries after N consecutive losing trades (0 = off)")
    p.add_argument("--cooldown-bars", type=int, help="length of the pause in bars")
    p.add_argument("--cooldown-on-stop-out", action="store_true", default=None, help="also pause after a stop-out")
    p.add_argument("--trailing-stop", type=float, help="close when price falls this fraction from its best close (0 = off)")
    p.add_argument("--quiet", action="store_true", help="only warnings on the console")


_OVERRIDES = {
    "strategy": "strategy.name", "symbol": "general.symbol", "timeframe": "general.timeframe",
    "seed": "data.seed", "bars": "data.bars", "cash": "paper.initial_cash", "fee_bps": "paper.fee_bps",
    "slippage_bps": "paper.slippage_bps", "max_position": "risk.max_position_fraction",
    "max_order_notional": "risk.max_order_notional", "stop_loss": "risk.stop_loss",
    "take_profit": "risk.take_profit", "daily_loss_limit": "risk.daily_loss_limit",
    "max_drawdown": "risk.max_drawdown", "allow_short": "risk.allow_short",
    "sizing_mode": "risk.sizing_mode", "risk_per_trade": "risk.risk_per_trade",
    "trailing_stop": "risk.trailing_stop", "loss_streak_limit": "risk.loss_streak_limit",
    "cooldown_bars": "risk.cooldown_bars", "cooldown_on_stop_out": "risk.cooldown_on_stop_out",
}


def config_from_args(args: argparse.Namespace) -> Config:
    ov: Dict[str, Any] = {}
    for attr, dotted in _OVERRIDES.items():
        v = getattr(args, attr, None)
        if v is not None:
            ov[dotted] = v
    if getattr(args, "csv", None):
        ov["data.source"] = "csv"
        ov["data.csv_path"] = args.csv
    if getattr(args, "param", None):
        raw_cfg_params: Dict[str, Any] = {}
        for item in args.param:
            if "=" not in item:
                raise ConfigError(["--param expects K=V, got %r" % item])
            k, v = item.split("=", 1)
            raw_cfg_params[k.strip()] = _parse_value(v)
        ov["strategy.params"] = raw_cfg_params
    return load_config(getattr(args, "config", None), ov)


def _print_summary(res: RunResult, out: Any) -> None:
    s = res.summary
    title = "SYNTHETIC data - not a real market" if s["synthetic_data"] else s["data"]
    print("== %s summary (%s) ==" % ("Run", title), file=out)
    rows = [
        ("strategy", "%s %s" % (s["strategy"], json.dumps(s["params"], sort_keys=True))),
        ("status", res.status), ("bars", s["bars"]),
        ("initial equity", "%.2f" % s["initial_equity"]), ("final equity", "%.2f" % s["final_equity"]),
        ("total return", "%+.2f %%" % s["total_return_pct"]),
        ("buy & hold (same data)", "%+.2f %%" % s["buy_and_hold_return_pct"]),
        ("max drawdown", "%.2f %%" % s["max_drawdown_pct"]),
        ("sharpe (annualized)", "%.2f" % s["sharpe_annualized"] if s["sharpe_annualized"] is not None else "n/a (paper mode keeps no curve)"),
        ("fills / closing fills", "%d / %d" % (s["fills"], s["closing_fills"])),
        ("win rate (closing fills)", "%.1f %%" % s["win_rate_pct"]),
        ("fees paid", "%.2f" % s["fees_paid"]),
        ("rejected orders", s["rejected_orders"]),
        ("risk vetoes", json.dumps(s["risk_vetoes"], sort_keys=True) if s["risk_vetoes"] else "none"),
        ("kill switch", ("TRIPPED: " + s["kill_reason"]) if s["kill_switch"] else "not tripped"),
    ]
    for k, v in rows:
        print("  %-26s %s" % (k, v), file=out)


def _install_signals(engine: Any) -> None:
    def handler(signum: int, frame: Any) -> None:
        engine.request_stop()
    for name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, name, None)
        if sig is not None:
            try:
                signal.signal(sig, handler)
            except (ValueError, OSError):  # not in the main thread
                pass


def cmd_backtest(args: argparse.Namespace, out: Any, env: Mapping[str, str]) -> int:
    cfg = config_from_args(args)
    if args.report and os.path.isdir(args.report):
        raise ConfigError(["--report must be a file path, but %s is a directory" % args.report])
    out_dir = args.out
    logs.setup_logging(out_dir, verbose=not args.quiet and args.verbose, stream=sys.stderr)
    print(BANNER, file=out)
    feed = build_feed(cfg)
    engine = build_engine(cfg, "backtest", feed, build_paper_broker(cfg), None, close_at_end=True, env={})
    res = engine.run()
    paths = write_outputs(res, out_dir)
    _print_summary(res, out)
    print("  wrote %s, %s, %s" % (paths["trades"], paths["equity"], paths["summary"]), file=out)
    if args.report:
        write_report(args.report, res, cfg.as_dict())
        print("  wrote %s (self-contained HTML report)" % args.report, file=out)
    return EXIT_OK


def cmd_sweep(args: argparse.Namespace, out: Any, env: Mapping[str, str]) -> int:
    cfg = config_from_args(args)
    grid = parse_grid(args.grid)  # validates and caps the grid before any data is loaded or run
    if cfg.data.source == "ccxt":
        raise SweepError("sweep works on synthetic or CSV data only (data.source = %r)" % cfg.data.source)
    logs.setup_logging(None, console=False)  # thousands of fills and kill-switch lines would drown the table
    feed = build_feed(cfg)
    bars = list(feed.bars())
    if not args.json:
        print(BANNER, file=out)
    result = run_sweep(cfg, bars, grid, args.split, feed.timeframe_seconds, feed.label)
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True), file=out)
    else:
        print(format_table(result, args.top), file=out)
    return EXIT_OK


def cmd_paper(args: argparse.Namespace, out: Any, env: Mapping[str, str]) -> int:
    cfg = config_from_args(args)
    state = args.state or cfg.general.state_path
    logs.setup_logging(cfg.general.log_dir, verbose=not args.quiet, stream=sys.stderr)
    print(BANNER, file=out)
    print("PAPER TRADING: simulated money only. State: %s" % state, file=out)
    feed = build_feed(cfg, delay=args.delay)
    if args.max_bars:
        feed = _Limited(feed, args.max_bars)
    engine = build_engine(cfg, "paper", feed, build_paper_broker(cfg), state, record=False, env=env)
    _install_signals(engine)
    inner = getattr(feed, "_feed", feed)
    if hasattr(inner, "should_stop"):
        inner.should_stop = lambda: engine.stop_requested
    res = engine.run()
    _print_summary(res, out)
    if res.status == "halted":
        print("HALTED by the kill switch. Review the situation, then: python -m tradingbot "
              "reset-killswitch --state %s" % state, file=out)
        return EXIT_HALTED
    return EXIT_OK


class _Limited:
    """Wrap a feed and stop after N new bars (used by `paper --max-bars`)."""

    def __init__(self, feed: Any, n: int):
        self._feed, self._n = feed, n
        self.label = feed.label
        self.timeframe_seconds = feed.timeframe_seconds

    @property
    def warmup(self) -> int:
        return self._feed.warmup

    def bars(self) -> Any:
        for i, b in enumerate(self._feed.bars()):
            if i >= self._n + self._feed.warmup:
                return
            yield b


def _state_equity(st: Dict[str, Any]) -> float:
    b = st["broker"]
    total = float(b["cash"])
    for sym, p in b.get("positions", {}).items():
        total += p["qty"] * b.get("last_prices", {}).get(sym, p["avg_price"])
    return total


def cmd_status(args: argparse.Namespace, out: Any, env: Mapping[str, str]) -> int:
    path = args.state or "state/paper-state.json"
    try:
        st = StateStore(path).load()
    except StateError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return EXIT_ERROR
    if st is None:
        print("No state file at %s (nothing has run yet)." % path, file=out)
        return EXIT_OK
    r, b, e = st["risk"], st["broker"], st.get("engine", {})
    info = {
        "symbol": st["symbol"], "mode": st.get("mode"), "data": e.get("data"),
        "bars_processed": e.get("bars_processed"), "last_bar_ts": e.get("last_ts"),
        "last_heartbeat_unix": e.get("heartbeat_unix"),
        "cash": round(b["cash"], 2), "equity": round(_state_equity(st), 2),
        "positions": b.get("positions", {}), "pending_orders": len(b.get("pending", [])),
        "fees_paid": round(b.get("fees_paid", 0.0), 2), "peak_equity": round(r["peak_equity"], 2),
        "kill_switch": {"tripped": r["killed"], "reason": r["kill_reason"]},
        "cooldown": {"bars_left": max(0, r.get("cooldown_until", 0) - r.get("bar_count", 0)),
                     "reason": r.get("cooldown_reason", ""), "loss_streak": r.get("loss_streak", 0)},
        "cooldown": {"bars_left": max(0, r.get("cooldown_until", 0) - r.get("bar_count", 0)),
                     "reason": r.get("cooldown_reason", ""), "loss_streak": r.get("loss_streak", 0)},
        "day_halted": r["day_halted"], "orders_today": r["orders_today"], "risk_vetoes": r["veto_counts"],
    }
    if args.json:
        print(json.dumps(info, indent=2, sort_keys=True), file=out)
        return EXIT_OK
    print("tradingbot status  (%s)" % path, file=out)
    for k, v in info.items():
        print("  %-22s %s" % (k, json.dumps(v, sort_keys=True) if isinstance(v, (dict, list)) else v), file=out)
    if r["killed"]:
        print("KILL SWITCH IS TRIPPED. The bot will not trade until `reset-killswitch`.", file=out)
    return EXIT_OK


def cmd_reset(args: argparse.Namespace, out: Any, env: Mapping[str, str], input_fn: Callable[[str], str]) -> int:
    path = args.state or "state/paper-state.json"
    store = StateStore(path)
    try:
        st = store.load()
    except StateError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return EXIT_ERROR
    if st is None:
        print("No state file at %s." % path, file=out)
        return EXIT_ERROR
    if not st["risk"]["killed"]:
        print("Kill switch is not tripped; nothing to reset.", file=out)
        return EXIT_OK
    print("Kill switch reason: %s" % st["risk"]["kill_reason"], file=out)
    if not args.yes:
        if input_fn("Type RESET to re-enable trading after you reviewed the situation: ").strip() != "RESET":
            print("Aborted.", file=out)
            return EXIT_REFUSED
    rm = RiskManager(RiskLimits())
    rm.load_dict(st["risk"])
    rm.reset_killswitch(_state_equity(st))
    st["risk"] = rm.to_dict()
    store.save(st)
    print("Kill switch reset. Peak equity re-based to %.2f." % _state_equity(st), file=out)
    return EXIT_OK


def cmd_strategies(args: argparse.Namespace, out: Any, env: Mapping[str, str]) -> int:
    for name, cls in sorted(available().items()):
        print("%-18s %s" % (name, cls.description), file=out)
        print("%-18s params: %s" % ("", json.dumps(cls.DEFAULT_PARAMS)), file=out)
    return EXIT_OK


def cmd_sample(args: argparse.Namespace, out: Any, env: Mapping[str, str]) -> int:
    feed = SyntheticFeed("SYNTH/USD", args.timeframe, args.seed, args.bars)
    write_csv(args.out, feed.generate())
    print("wrote %d SYNTHETIC bars (seed %d, %s) to %s" % (args.bars, args.seed, args.timeframe, args.out), file=out)
    return EXIT_OK


def cmd_live(args: argparse.Namespace, out: Any, env: Mapping[str, str],
             input_fn: Callable[[str], str], ccxt_module: Any, interactive: bool) -> int:
    cfg = config_from_args(args)
    mainnet = bool(args.live)
    mode = "MAINNET (REAL MONEY)" if mainnet else "sandbox/testnet"
    print(BANNER, file=out)
    print(LIVE_WARNING % mode, file=out)
    logs.setup_logging(cfg.general.log_dir, verbose=not args.quiet, stream=sys.stderr)
    logs.REDACTOR.add_from_env(env)
    try:
        check_gates(mainnet, args.i_understand_the_risks, cfg.live, env, input_fn, interactive)
    except LiveGateError as exc:
        print("REFUSING TO START live trading:", file=out)
        for p in exc.problems:
            print("  - %s" % p, file=out)
        return EXIT_REFUSED
    cfg_d = cfg.as_dict()
    cfg_d["data"]["source"] = "ccxt"
    cfg_d["data"]["exchange"] = cfg.live.exchange
    from .config import validate
    cfg2 = validate(cfg_d)
    limits = dataclasses.replace(
        cfg2.risk_limits(),
        # 5 % headroom: the broker re-checks the cap at the live price, which may have moved
        max_order_notional=min(cfg2.risk.max_order_notional, cfg2.live.max_order_notional * 0.95),
        allow_short=False)
    broker = CcxtBroker(cfg2.live.exchange, cfg2.general.symbol, env, sandbox=not mainnet,
                        max_order_notional=cfg2.live.max_order_notional, ccxt_module=ccxt_module)
    feed = build_feed(cfg2, sandbox=not mainnet, ccxt_module=ccxt_module)
    inner = feed
    if args.max_bars:
        feed = _Limited(feed, args.max_bars)
    engine = build_engine(cfg2, "live-mainnet" if mainnet else "live-sandbox", feed, broker,
                          cfg2.live.state_path, record=False, env=env, limits=limits)
    inner.should_stop = lambda: engine.stop_requested  # type: ignore[attr-defined]
    _install_signals(engine)
    print("Broker: %r  (max order notional %.2f)" % (broker, cfg2.live.max_order_notional), file=out)
    res = engine.run()
    _print_summary(res, out)
    return EXIT_HALTED if res.status == "halted" else EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="tradingbot", description=BANNER)
    ap.add_argument("--version", action="version", version="tradingbot " + __version__)
    sub = ap.add_subparsers(dest="cmd")
    p = sub.add_parser("backtest", help="fast replay, writes trades.csv / equity.csv / summary.json")
    add_common(p)
    p.add_argument("--out", default="backtest-out")
    p.add_argument("--verbose", action="store_true", help="print every order/fill")
    p.add_argument("--report", metavar="FILE.html", help="also write a self-contained HTML report (inline SVG charts)")
    p = sub.add_parser("sweep", help="run a strategy over a parameter grid with an in-sample/out-of-sample split")
    add_common(p)
    p.add_argument("--grid", required=True, metavar="SPEC",
                   help='parameters to vary, e.g. "fast=5:20:5,slow=20:60:10" (start:stop:step, or a|b|c); '
                        "at most 200 combinations")
    p.add_argument("--split", type=float, default=DEFAULT_SPLIT, help="in-sample fraction of the data (default 0.7)")
    p.add_argument("--top", type=int, default=20, help="rows to print (default 20)")
    p.add_argument("--json", action="store_true", help="print the full result as JSON")
    p = sub.add_parser("paper", help="paper trading with persistent state (resumable)")
    add_common(p)
    p.add_argument("--state")
    p.add_argument("--delay", type=float, default=0.0, help="seconds to wait between replayed bars")
    p.add_argument("--max-bars", type=int, help="stop after this many new bars")
    p = sub.add_parser("status", help="show the persisted state")
    p.add_argument("--state")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("reset-killswitch", help="re-enable trading after a kill switch trip")
    p.add_argument("--state")
    p.add_argument("--yes", action="store_true", help="skip the interactive confirmation")
    sub.add_parser("strategies", help="list built-in strategies")
    p = sub.add_parser("sample-data", help="write a synthetic OHLCV CSV")
    p.add_argument("--out", default="sample.csv")
    p.add_argument("--bars", type=int, default=2000)
    p.add_argument("--seed", type=int, default=42)
    p.add_argument("--timeframe", default="1h")
    p = sub.add_parser("live", help="EXPERIMENTAL exchange trading (sandbox by default; see README)")
    add_common(p)
    p.add_argument("--live", action="store_true", help="select MAINNET (real money); needs all other gates")
    p.add_argument("--i-understand-the-risks", action="store_true")
    p.add_argument("--max-bars", type=int, help="stop after this many new bars (smoke tests)")
    return ap


def main(argv: Optional[List[str]] = None, env: Optional[Mapping[str, str]] = None,
         input_fn: Optional[Callable[[str], str]] = None, ccxt_module: Any = None,
         out: Any = None, interactive: Optional[bool] = None) -> int:
    out = out or sys.stdout
    env = os.environ if env is None else env
    input_fn = input_fn or input
    if interactive is None:
        interactive = bool(getattr(sys.stdin, "isatty", lambda: False)())
    args = build_parser().parse_args(argv)
    if not args.cmd:
        build_parser().print_help(out)
        return EXIT_ERROR
    try:
        if args.cmd == "backtest":
            return cmd_backtest(args, out, env)
        if args.cmd == "sweep":
            return cmd_sweep(args, out, env)
        if args.cmd == "paper":
            return cmd_paper(args, out, env)
        if args.cmd == "status":
            return cmd_status(args, out, env)
        if args.cmd == "reset-killswitch":
            return cmd_reset(args, out, env, input_fn)
        if args.cmd == "strategies":
            return cmd_strategies(args, out, env)
        if args.cmd == "sample-data":
            return cmd_sample(args, out, env)
        if args.cmd == "live":
            return cmd_live(args, out, env, input_fn, ccxt_module, interactive)
    except (ConfigError, FeedError, StateError, StrategyError, BrokerError, SweepError) as exc:
        print("error: %s" % exc, file=sys.stderr)
        return EXIT_ERROR
    return EXIT_ERROR
