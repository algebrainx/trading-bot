"""The trading loop: feed -> strategy -> risk -> broker -> state/log.

The same ``Engine`` runs backtests and paper trading (and the experimental live
adapter); a backtest is just paper trading without delays and with an in-memory
state store. It is deterministic: identical data + config => identical output."""
from __future__ import annotations

import csv
import json
import logging
import math
import os
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

from . import indicators as ind
from . import logs
from .broker import Broker, BrokerError, PaperBroker
from .feeds import DataFeed
from .models import Bar, Fill, Order, Portfolio
from .risk import Decision, RiskManager
from .state import StateError, StateStore
from .strategies import Strategy, StrategyContext


@dataclass
class RunResult:
    status: str  # "completed" | "stopped" | "halted"
    bars_processed: int
    summary: Dict[str, Any]
    trades: List[Dict[str, Any]] = field(default_factory=list)
    equity_rows: List[Dict[str, Any]] = field(default_factory=list)


class Engine:
    def __init__(self, symbol: str, feed: DataFeed, strategy: Strategy, broker: Broker,
                 risk: RiskManager, store: StateStore, mode: str = "paper",
                 history_limit: int = 2000, heartbeat_bars: int = 24, close_at_end: bool = False,
                 record: bool = True, notifier: Any = None, notify_fills: bool = False,
                 clock: Callable[[], float] = time.time):
        self.symbol = symbol
        self.feed = feed
        self.strategy = strategy
        self.broker = broker
        self.risk = risk
        self.store = store
        self.mode = mode
        self.history_limit = max(history_limit, 50)
        self.heartbeat_bars = max(1, heartbeat_bars)
        self.close_at_end = close_at_end
        self.record = record
        self.notifier = notifier
        self.notify_fills = notify_fills
        self.clock = clock
        self.log = logs.get_logger()
        self._stop = False
        self.bars: List[Bar] = []
        self.closes: List[float] = []
        self.highs: List[float] = []
        self.lows: List[float] = []
        self.last_ts = 0
        self.bars_processed = 0
        self.trades: List[Dict[str, Any]] = []
        self.equity_rows: List[Dict[str, Any]] = []
        self.rejections = 0
        self.first_close: Optional[float] = None
        self.last_close: Optional[float] = None
        self.initial_equity: Optional[float] = None
        self._peak = 0.0
        self._max_dd = 0.0
        self._restore()
        prev_listener = self.risk.listener
        self.risk.listener = self._on_risk_event
        self._prev_listener = prev_listener

    # ---- control -------------------------------------------------------
    @property
    def stop_requested(self) -> bool:
        return self._stop

    def request_stop(self) -> None:
        self._stop = True

    def _notify(self, text: str) -> None:
        if self.notifier is not None:
            self.notifier.send(text)

    def _on_risk_event(self, kind: str, text: str) -> None:
        self.log.critical(text, extra={"event": kind, "data": {}})
        self._notify("[tradingbot] " + text)
        if self._prev_listener:
            self._prev_listener(kind, text)

    # ---- persistence -----------------------------------------------------
    def _restore(self) -> None:
        st = self.store.load()
        if not st:
            return
        if st.get("symbol") != self.symbol:
            raise StateError("State belongs to symbol %r but this run trades %r. Use a different "
                             "state file or reset it." % (st.get("symbol"), self.symbol))
        self.broker.load_dict(st["broker"])
        self.risk.load_dict(st["risk"])
        e = st.get("engine", {})
        self.last_ts = int(e.get("last_ts", 0))
        self.bars_processed = int(e.get("bars_processed", 0))
        self.initial_equity = e.get("initial_equity")
        self.first_close = e.get("first_close")
        self._peak = float(e.get("peak_equity_seen", 0.0))
        self._max_dd = float(e.get("max_drawdown_seen", 0.0))

    def snapshot(self) -> Dict[str, Any]:
        return {
            "symbol": self.symbol, "mode": self.mode,
            "broker": self.broker.to_dict(), "risk": self.risk.to_dict(),
            "engine": {"last_ts": self.last_ts, "bars_processed": self.bars_processed,
                       "heartbeat_unix": int(self.clock()), "data": self.feed.label,
                       "initial_equity": self.initial_equity, "first_close": self.first_close,
                       "peak_equity_seen": self._peak, "max_drawdown_seen": self._max_dd},
        }

    # ---- main loop -------------------------------------------------------
    def run(self) -> RunResult:
        status = "completed"
        if self.risk.killed:
            self.log.critical("KILL SWITCH is active (%s). Flattening and halting; run "
                              "`reset-killswitch` after you have reviewed the situation." % self.risk.kill_reason,
                              extra={"event": "kill_switch_active", "data": {}})
        self.log.info("start mode=%s symbol=%s data=%s strategy=%s" % (
            self.mode, self.symbol, self.feed.label, self.strategy.name),
            extra={"event": "start", "data": {"params": self.strategy.params}})
        if self.feed.label.startswith("SYNTHETIC"):
            self.log.warning("DATA IS SYNTHETIC (random numbers, not a market). Results mean nothing "
                             "about real trading.", extra={"event": "synthetic_data", "data": {}})
        self._notify("[tradingbot] %s started (%s, %s)" % (self.mode, self.symbol, self.feed.label))
        if self.risk.killed and self._flat_and_idle():
            return self._finish("halted")
        for idx, bar in enumerate(self.feed.bars()):
            if self._stop:
                status = "stopped"
                break
            self._append(bar)
            if idx < self.feed.warmup or bar.ts <= self.last_ts:
                continue  # history only: warmup or already processed before a restart
            self._on_bar(bar)
            if self.risk.killed and self._flat_and_idle():
                status = "halted"
                break
            if self._stop:
                status = "stopped"
                break
        if status == "completed" and self.close_at_end:
            self._close_at_end()
        return self._finish(status)

    def _flat_and_idle(self) -> bool:
        return (abs(self.broker.position(self.symbol).qty) < 1e-12
                and self.broker.pending_count(self.symbol) == 0)

    def _append(self, bar: Bar) -> None:
        self.bars.append(bar)
        self.closes.append(bar.close)
        self.highs.append(bar.high)
        self.lows.append(bar.low)
        if len(self.bars) > 2 * self.history_limit:
            for lst in (self.bars, self.closes, self.highs, self.lows):
                del lst[:-self.history_limit]

    def _on_bar(self, bar: Bar) -> None:
        sym = self.symbol
        already = self.broker.has_order_prefix("tb-%s-%d-" % (sym, bar.ts))
        fills = self.broker.advance(sym, bar)
        for f in fills:
            self._handle_fill(f)
        pos = self.broker.position(sym)
        equity = self.broker.equity({sym: bar.close})
        if self.initial_equity is None:
            self.initial_equity = equity
            self.first_close = bar.close
        self.last_close = bar.close
        self._peak = max(self._peak, equity)
        if self._peak > 0:
            self._max_dd = max(self._max_dd, (self._peak - equity) / self._peak)
        self.risk.observe(bar.ts, equity)
        extras: Dict[str, Any] = {}
        lim = self.risk.limits
        if lim.sizing_mode == "atr" or lim.trailing_atr_mult > 0:
            a = ind.atr(self.highs, self.lows, self.closes, lim.atr_period)  # closed bars only
            if a is not None:
                extras["atr"] = a
        pf = Portfolio(sym, bar.ts, bar.close, self.broker.cash, equity, pos.qty, pos.avg_price,
                       self.broker.pending_count(sym), extras)
        if already:
            self.log.debug("bar %d already handled before restart; skipping decisions" % bar.ts,
                           extra={"event": "bar_skipped", "data": {}})
            decision = Decision()
        else:
            signal = None
            if not self.risk.killed and not self.risk.day_halted:
                ctx = StrategyContext(sym, self.bars, self.closes, self.highs, self.lows, bar.ts,
                                      bar.close, pos.qty, pos.avg_price, equity, self.broker.cash,
                                      self.risk.limits.max_position_fraction)
                signal = self.strategy.on_bar(ctx)
            decision = self.risk.review(signal, pf)
            for v in decision.vetoes:
                self.log.warning("RISK VETO [%s] %s" % (v.rule, v.detail),
                                 extra={"event": "risk_veto", "data": {"rule": v.rule, "ts": v.ts}})
            for n in decision.notes:
                self.log.info("risk: " + n, extra={"event": "risk_note", "data": {}})
            for o in decision.orders:
                self._submit(o)
        self.last_ts = bar.ts
        self.bars_processed += 1
        if self.record:
            self.equity_rows.append({"ts": bar.ts, "close": bar.close, "equity": equity,
                                     "cash": self.broker.cash, "position_qty": pos.qty,
                                     "drawdown": (self._peak - equity) / self._peak if self._peak > 0 else 0.0})
        if self.bars_processed % self.heartbeat_bars == 0:
            self.log.info("heartbeat bars=%d equity=%.2f pos=%.6f killed=%s" % (
                self.bars_processed, equity, pos.qty, self.risk.killed),
                extra={"event": "heartbeat", "data": {"ts": bar.ts}})
        self.store.save(self.snapshot())

    def _submit(self, o: Order) -> None:
        if self.broker.has_order(o.id):
            self.log.info("duplicate order id %s ignored" % o.id, extra={"event": "duplicate_order", "data": {}})
            return
        self.log.info("ORDER %s %s %.6f (%s)" % (o.id, o.side.upper(), o.qty, o.reason),
                      extra={"event": "order", "data": o.to_dict()})
        try:
            fill = self.broker.submit(o)
        except BrokerError as exc:
            self.log.error("order %s refused by broker: %s" % (o.id, exc), extra={"event": "order_error", "data": {}})
            return
        if fill is not None:
            self._handle_fill(fill)

    def _handle_fill(self, f: Fill) -> None:
        if f.status != "filled":
            self.rejections += 1
            self.log.warning("ORDER %s %s: %s" % (f.order_id, f.status.upper(), f.reason),
                             extra={"event": "order_" + f.status, "data": f.to_dict()})
            return
        row = {"ts": f.ts, "order_id": f.order_id, "side": f.side, "qty": f.qty, "price": f.price,
               "fee": f.fee, "realized": f.realized, "net_pnl": f.net_pnl, "reason": f.reason}
        self.trades.append(row)
        if f.realized != 0.0:
            self.risk.record_trade(f.net_pnl)  # closing fill: feeds the loss-streak cooldown
        self.log.info("FILL %s %.6f @ %.4f fee=%.4f" % (f.side.upper(), f.qty, f.price, f.fee),
                      extra={"event": "fill", "data": row})
        if self.notify_fills:
            self._notify("[tradingbot] FILL %s %.6f %s @ %.4f" % (f.side.upper(), f.qty, self.symbol, f.price))

    def _close_at_end(self) -> None:
        """Backtest convenience: close the position at the last close (normal fee + slippage)."""
        pos = self.broker.position(self.symbol)
        if abs(pos.qty) < 1e-12 or self.last_close is None:
            return
        ts = self.last_ts
        o = Order("tb-%s-%d-end" % (self.symbol, ts), self.symbol, "sell" if pos.qty > 0 else "buy",
                  abs(pos.qty), reduce_only=True, reason="close at end of data", ts=ts)
        self.broker.submit(o)
        step = getattr(self.feed, "timeframe_seconds", 3600)
        c = self.last_close
        for f in self.broker.advance(self.symbol, Bar(ts + step, c, c, c, c, 0.0)):
            self._handle_fill(f)
        if self.record and self.equity_rows:
            eq = self.broker.equity({self.symbol: c})
            self.equity_rows[-1]["equity"] = eq
            self.equity_rows[-1]["cash"] = self.broker.cash
            self.equity_rows[-1]["position_qty"] = 0.0
        self.store.save(self.snapshot())

    def _finish(self, status: str) -> RunResult:
        self.store.save(self.snapshot())
        summary = self.summary()
        self.log.info("%s after %d bars" % (status, self.bars_processed),
                      extra={"event": "stop", "data": {"status": status}})
        self._notify("[tradingbot] %s (%s): equity %.2f" % (status, self.symbol, summary["final_equity"]))
        return RunResult(status, self.bars_processed, summary, self.trades, self.equity_rows)

    # ---- metrics ---------------------------------------------------------
    def summary(self) -> Dict[str, Any]:
        px = {self.symbol: self.last_close} if self.last_close is not None else None
        final = self.broker.equity(px)
        initial = self.initial_equity if self.initial_equity is not None else final
        rows = self.equity_rows
        ppy = 365.0 * 86400.0 / max(1, getattr(self.feed, "timeframe_seconds", 3600))
        sharpe: Optional[float] = None
        max_dd = self._max_dd
        if len(rows) > 2:
            eq = [r["equity"] for r in rows]
            rets = [eq[i] / eq[i - 1] - 1.0 for i in range(1, len(eq)) if eq[i - 1] > 0]
            if len(rets) > 1:
                m = sum(rets) / len(rets)
                sd = math.sqrt(sum((r - m) ** 2 for r in rets) / (len(rets) - 1))
                sharpe = (m / sd) * math.sqrt(ppy) if sd > 0 else 0.0
            else:
                sharpe = 0.0
        closing = [t for t in self.trades if t["realized"] != 0.0]
        wins = [t for t in closing if t["net_pnl"] > 0]
        fees = getattr(self.broker, "fees_paid", sum(t["fee"] for t in self.trades))
        bh = (self.last_close / self.first_close - 1.0) if self.first_close and self.last_close else 0.0
        return {
            "data": self.feed.label,
            "synthetic_data": self.feed.label.startswith("SYNTHETIC"),
            "strategy": self.strategy.name,
            "params": self.strategy.params,
            "bars": self.bars_processed,
            "initial_equity": round(initial, 2),
            "final_equity": round(final, 2),
            "total_return_pct": round((final / initial - 1.0) * 100, 2) if initial else 0.0,
            "buy_and_hold_return_pct": round(bh * 100, 2),
            "max_drawdown_pct": round(max_dd * 100, 2),
            "sharpe_annualized": round(sharpe, 2) if sharpe is not None else None,
            "fills": len(self.trades),
            "closing_fills": len(closing),
            "win_rate_pct": round(100.0 * len(wins) / len(closing), 1) if closing else 0.0,
            "fees_paid": round(fees, 2),
            "rejected_orders": self.rejections,
            "risk_vetoes": dict(self.risk.veto_counts),
            "kill_switch": self.risk.killed,
            "kill_reason": self.risk.kill_reason,
        }


def write_outputs(result: RunResult, out_dir: str) -> Dict[str, str]:
    os.makedirs(out_dir, exist_ok=True)
    paths = {"trades": os.path.join(out_dir, "trades.csv"),
             "equity": os.path.join(out_dir, "equity.csv"),
             "summary": os.path.join(out_dir, "summary.json")}
    tcols = ["ts", "order_id", "side", "qty", "price", "fee", "realized", "net_pnl", "reason"]
    with open(paths["trades"], "w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=tcols, lineterminator="\n")
        w.writeheader()
        w.writerows(result.trades)
    ecols = ["ts", "close", "equity", "cash", "position_qty", "drawdown"]
    with open(paths["equity"], "w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=ecols, lineterminator="\n")
        w.writeheader()
        w.writerows(result.equity_rows)
    with open(paths["summary"], "w", encoding="utf-8", newline="\n") as fh:
        json.dump(dict(result.summary, status=result.status), fh, indent=2)
        fh.write("\n")
    return paths
