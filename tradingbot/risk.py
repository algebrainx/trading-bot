"""RiskManager: sits BETWEEN strategy and broker and can veto or resize anything.

Order of checks every bar (first match wins):
  1. kill switch (max drawdown breached): flatten, then halt until manual reset
  2. daily loss limit: flatten, no new entries until the next UTC day
  3. per-position stop-loss / take-profit / ATR stop / trailing stop (evaluated on the bar close)
  4. cooldown (after a loss streak or a stop-out): no NEW exposure for M bars, exits stay possible
  5. strategy signal -> symbol allow-list, shorting, sizing, order cap,
     cash buffer, order-rate limits

Exits (kill switch, daily limit, stop-loss, take-profit) are never blocked by
rate limits, order caps or the allow-list: getting out must always be possible.
All fractions are decimals (0.05 = 5 %); 0 disables the optional limits."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional

from .models import Order, Portfolio, Signal

EPS = 1e-9


@dataclass
class RiskLimits:
    max_position_fraction: float = 0.25   # max |position value| / equity at Signal.target = +-1
    max_order_notional: float = 1000.0    # hard cap per entry/resize order, in quote currency
    stop_loss: float = 0.05               # close a position that lost this fraction vs entry (0 = off)
    take_profit: float = 0.10             # close a position that gained this fraction (0 = off)
    daily_loss_limit: float = 0.03        # flatten + pause for the UTC day at this loss vs day start (0 = off)
    max_drawdown: float = 0.15            # KILL SWITCH: drawdown from peak equity (0 = off, not recommended)
    max_orders_per_minute: int = 5
    max_orders_per_day: int = 50
    min_cash_buffer: float = 0.10         # keep at least this fraction of equity in cash
    min_order_notional: float = 10.0      # ignore trades smaller than this
    rebalance_band: float = 0.15          # ignore size changes smaller than this fraction of the max position
    allow_short: bool = False
    allowed_symbols: List[str] = field(default_factory=list)
    # --- optional ATR sizing and trailing stop (off by default: sizing_mode "fraction", no trailing stop) ---
    sizing_mode: str = "fraction"         # "fraction": Signal.target * max_position_fraction; "atr": risk-based size
    risk_per_trade: float = 0.01          # atr mode: fraction of equity lost if price moves atr_stop_mult*ATR against us
    atr_period: int = 14                  # ATR lookback in bars
    atr_stop_mult: float = 2.0            # atr mode: stop distance = atr_stop_mult * ATR (also enforced as an exit)
    trailing_stop: float = 0.0            # close when price falls this fraction from its best close since entry (0 = off)
    trailing_atr_mult: float = 0.0        # close when price falls this many ATRs from its best close (0 = off)
    # --- optional cooldown after losses (off by default) ---
    loss_streak_limit: int = 0            # pause entries after this many consecutive losing closing fills (0 = off)
    cooldown_on_stop_out: bool = False    # also pause after a stop-loss / ATR stop / trailing stop exit
    cooldown_bars: int = 24               # length of the pause, in bars


@dataclass
class Veto:
    ts: int
    rule: str
    detail: str


@dataclass
class Decision:
    orders: List[Order] = field(default_factory=list)
    vetoes: List[Veto] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)


def make_order_id(symbol: str, ts: int, idx: int) -> str:
    return "tb-%s-%d-%d" % (symbol, ts, idx)


def _day(ts: int) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")


class RiskManager:
    def __init__(self, limits: RiskLimits, listener: Optional[Callable[[str, str], None]] = None):
        self.limits = limits
        self.listener = listener  # called as listener(kind, text) on kill / daily halt
        self.killed = False
        self.kill_reason = ""
        self.kill_ts = 0
        self.day = ""
        self.day_start_equity = 0.0
        self.day_halted = False
        self.peak_equity = 0.0
        self.orders_today = 0
        self.recent_order_ts: List[int] = []
        self.veto_counts: Dict[str, int] = {}
        self.extreme_price = 0.0   # best close since entry (high for longs, low for shorts)
        self.entry_atr = 0.0       # ATR when the current position was first seen (atr mode stop distance)
        self.track_side = 0        # +1 long, -1 short, 0 flat
        self.bar_count = 0         # bars observed so far (one per distinct bar timestamp)
        self.last_obs_ts = 0
        self.loss_streak = 0       # consecutive losing closing fills
        self.cooldown_until = 0    # entries are blocked while bar_count < cooldown_until
        self.cooldown_reason = ""

    # ---- persistence -------------------------------------------------
    def to_dict(self) -> Dict[str, Any]:
        return {
            "killed": self.killed, "kill_reason": self.kill_reason, "kill_ts": self.kill_ts,
            "day": self.day, "day_start_equity": self.day_start_equity, "day_halted": self.day_halted,
            "peak_equity": self.peak_equity, "orders_today": self.orders_today,
            "recent_order_ts": list(self.recent_order_ts), "veto_counts": dict(self.veto_counts),
            "extreme_price": self.extreme_price, "entry_atr": self.entry_atr, "track_side": self.track_side,
            "bar_count": self.bar_count, "last_obs_ts": self.last_obs_ts, "loss_streak": self.loss_streak,
            "cooldown_until": self.cooldown_until, "cooldown_reason": self.cooldown_reason,
        }

    def load_dict(self, d: Dict[str, Any]) -> None:
        self.killed = bool(d.get("killed", False))
        self.kill_reason = d.get("kill_reason", "")
        self.kill_ts = int(d.get("kill_ts", 0))
        self.day = d.get("day", "")
        self.day_start_equity = float(d.get("day_start_equity", 0.0))
        self.day_halted = bool(d.get("day_halted", False))
        self.peak_equity = float(d.get("peak_equity", 0.0))
        self.orders_today = int(d.get("orders_today", 0))
        self.recent_order_ts = [int(x) for x in d.get("recent_order_ts", [])]
        self.veto_counts = {k: int(v) for k, v in d.get("veto_counts", {}).items()}
        self.extreme_price = float(d.get("extreme_price", 0.0))
        self.entry_atr = float(d.get("entry_atr", 0.0))
        self.track_side = int(d.get("track_side", 0))
        self.bar_count = int(d.get("bar_count", 0))
        self.last_obs_ts = int(d.get("last_obs_ts", 0))
        self.loss_streak = int(d.get("loss_streak", 0))
        self.cooldown_until = int(d.get("cooldown_until", 0))
        self.cooldown_reason = d.get("cooldown_reason", "")

    # ---- state transitions ------------------------------------------
    def _emit(self, kind: str, text: str) -> None:
        if self.listener:
            try:
                self.listener(kind, text)
            except Exception:
                pass

    def observe(self, ts: int, equity: float) -> None:
        """Feed the latest equity (mark-to-market at the bar close). May trip limits."""
        if ts != self.last_obs_ts:
            self.last_obs_ts = ts
            self.bar_count += 1
        day = _day(ts)
        if day != self.day:
            self.day = day
            self.day_start_equity = equity
            self.day_halted = False
            self.orders_today = 0
        if self.peak_equity <= 0 or (equity > self.peak_equity and not self.killed):
            self.peak_equity = max(self.peak_equity, equity)
        lim = self.limits
        if not self.killed and lim.max_drawdown > 0 and self.peak_equity > 0:
            dd = (self.peak_equity - equity) / self.peak_equity
            if dd >= lim.max_drawdown - EPS:
                self.killed = True
                self.kill_ts = ts
                self.kill_reason = "drawdown %.2f%% >= max_drawdown %.2f%%" % (dd * 100, lim.max_drawdown * 100)
                self._emit("kill_switch", "KILL SWITCH: " + self.kill_reason)
        if not self.day_halted and lim.daily_loss_limit > 0 and self.day_start_equity > 0:
            loss = (self.day_start_equity - equity) / self.day_start_equity
            if loss >= lim.daily_loss_limit - EPS:
                self.day_halted = True
                self._emit("daily_loss", "Daily loss limit hit (%.2f%%); no new entries until next UTC day"
                           % (loss * 100))

    # ---- cooldown ----------------------------------------------------
    @property
    def cooldown_bars_left(self) -> int:
        return max(0, self.cooldown_until - self.bar_count)

    def _start_cooldown(self, reason: str) -> None:
        """Block new exposure for the next ``cooldown_bars`` bars (extends, never shortens, a running pause)."""
        until = self.bar_count + self.limits.cooldown_bars + 1
        if until > self.cooldown_until:
            self.cooldown_until = until
            self.cooldown_reason = reason
        self._emit("cooldown", "COOLDOWN: %s; no new entries for %d bars" % (reason, self.limits.cooldown_bars))

    def record_trade(self, net_pnl: float) -> None:
        """Feed the net PnL of every CLOSING fill (called by the engine). N losses in a row start the cooldown."""
        lim = self.limits
        if lim.loss_streak_limit <= 0 or abs(net_pnl) <= EPS:
            return
        if net_pnl > 0:
            self.loss_streak = 0
            return
        self.loss_streak += 1
        if self.loss_streak >= lim.loss_streak_limit:
            streak = self.loss_streak
            self.loss_streak = 0  # a new streak must build up after the pause
            self._start_cooldown("%d consecutive losing trades" % streak)

    def reset_killswitch(self, equity: float) -> None:
        """Manual reset. Peak equity restarts from the current equity."""
        self.killed = False
        self.kill_reason = ""
        self.kill_ts = 0
        self.peak_equity = equity
        self.day_halted = False
        self.day_start_equity = equity

    @property
    def halted(self) -> bool:
        return self.killed

    # ---- decisions ---------------------------------------------------
    def _veto(self, dec: Decision, ts: int, rule: str, detail: str) -> None:
        dec.vetoes.append(Veto(ts, rule, detail))
        self.veto_counts[rule] = self.veto_counts.get(rule, 0) + 1

    def _count_order(self, ts: int) -> None:
        self.orders_today += 1
        self.recent_order_ts = [t for t in self.recent_order_ts if t > ts - 60] + [ts]

    def _flatten(self, p: Portfolio, reason: str, dec: Decision, idx: int) -> None:
        if abs(p.qty) <= EPS:
            return
        if p.pending_orders:
            dec.notes.append("flatten (%s) not re-sent: order already in flight" % reason)
            return
        side = "sell" if p.qty > 0 else "buy"
        dec.orders.append(Order(make_order_id(p.symbol, p.ts, idx), p.symbol, side, abs(p.qty),
                                reduce_only=True, reason=reason, ts=p.ts))

    def _track_position(self, p: Portfolio) -> None:
        """Keep the best close since entry and the entry ATR. Runs on every bar, whatever else happens."""
        side = 0 if abs(p.qty) <= EPS else (1 if p.qty > 0 else -1)
        atr = p.extras.get("atr")
        if side != self.track_side:
            self.track_side = side
            self.extreme_price = p.price if side else 0.0
            self.entry_atr = 0.0
        elif side > 0:
            self.extreme_price = max(self.extreme_price, p.price)
        elif side < 0:
            self.extreme_price = min(self.extreme_price, p.price)
        if side and self.entry_atr <= 0 and atr and atr > 0:
            self.entry_atr = float(atr)

    def _protective_exit(self, p: Portfolio) -> Optional[str]:
        """Reason to close the position because of the ATR stop or the trailing stop, else None."""
        lim = self.limits
        if abs(p.qty) <= EPS or self.track_side == 0:
            return None
        d = float(self.track_side)
        if lim.sizing_mode == "atr" and self.entry_atr > 0 and p.avg_entry > 0:
            stop = p.avg_entry - d * lim.atr_stop_mult * self.entry_atr
            if d * (p.price - stop) <= EPS:
                return "ATR stop %.2f x ATR %.4f (stop level %.4f)" % (lim.atr_stop_mult, self.entry_atr, stop)
        if self.extreme_price > 0:
            if lim.trailing_stop > 0:
                level = self.extreme_price * (1 - d * lim.trailing_stop)
                if d * (p.price - level) <= EPS:
                    return "trailing-stop %.2f%% from best close %.4f (level %.4f)" % (
                        lim.trailing_stop * 100, self.extreme_price, level)
            atr = p.extras.get("atr")
            if lim.trailing_atr_mult > 0 and atr and atr > 0:
                level = self.extreme_price - d * lim.trailing_atr_mult * atr
                if d * (p.price - level) <= EPS:
                    return "trailing-stop %.2f x ATR %.4f from best close %.4f (level %.4f)" % (
                        lim.trailing_atr_mult, atr, self.extreme_price, level)
        return None

    def _after_stop_out(self, dec: Decision, what: str) -> None:
        if self.limits.cooldown_on_stop_out and dec.orders:  # only when an exit order was really issued
            self._start_cooldown("stopped out (%s)" % what)

    def review(self, signal: Optional[Signal], p: Portfolio) -> Decision:
        lim = self.limits
        dec = Decision()
        self._track_position(p)
        if self.killed:
            self._flatten(p, "kill switch: " + self.kill_reason, dec, 0)
            if signal is not None and signal.target is not None:
                self._veto(dec, p.ts, "kill_switch", "bot halted until manual reset-killswitch")
            return dec
        if self.day_halted:
            self._flatten(p, "daily loss limit", dec, 0)
            if signal is not None and signal.target is not None:
                self._veto(dec, p.ts, "daily_loss_limit", "trading paused until next UTC day")
            return dec
        if abs(p.qty) > EPS and p.avg_entry > 0:
            direction = 1.0 if p.qty > 0 else -1.0
            move = direction * (p.price - p.avg_entry) / p.avg_entry
            if lim.stop_loss > 0 and move <= -lim.stop_loss + EPS:
                self._flatten(p, "stop-loss %.2f%% (%.2f%% vs entry)" % (lim.stop_loss * 100, move * 100),
                              dec, 0)
                self._after_stop_out(dec, "stop-loss")
                return dec
            if lim.take_profit > 0 and move >= lim.take_profit - EPS:
                self._flatten(p, "take-profit %.2f%% (%.2f%% vs entry)" % (lim.take_profit * 100, move * 100),
                              dec, 0)
                return dec
            why = self._protective_exit(p)
            if why:
                self._flatten(p, why, dec, 0)
                self._after_stop_out(dec, why.split(" ")[0] if why.startswith("trailing") else "ATR stop")
                return dec
        if signal is None or signal.target is None:
            return dec
        return self._size(signal, p, dec)

    def _size(self, signal: Signal, p: Portfolio, dec: Decision) -> Decision:
        lim = self.limits
        target = signal.target
        assert target is not None
        if p.symbol not in lim.allowed_symbols and not (abs(p.qty) > EPS and target == 0):
            self._veto(dec, p.ts, "symbol_allowlist", "%s is not in allowed_symbols" % p.symbol)
            return dec
        if target < 0 and not lim.allow_short:
            dec.notes.append("short not allowed: target %.2f clamped to 0" % target)
            target = 0.0
        if p.equity <= 0 or p.price <= 0:
            self._veto(dec, p.ts, "no_equity", "equity or price not positive")
            return dec
        max_qty = lim.max_position_fraction * p.equity / p.price
        if lim.sizing_mode == "atr" and target != 0:
            atr = p.extras.get("atr")
            if not atr or atr <= 0:
                self._veto(dec, p.ts, "atr_unavailable", "ATR sizing needs %d+ bars of history" % (lim.atr_period + 1))
                return dec
            risk_qty = lim.risk_per_trade * p.equity / (lim.atr_stop_mult * atr)
            desired_qty = target * min(risk_qty, max_qty)
            dec.notes.append("atr sizing: risk %.2f%% of equity / (%.2f x ATR %.4f) = %.6f units (cap %.6f)" % (
                lim.risk_per_trade * 100, lim.atr_stop_mult, atr, risk_qty, max_qty))
        else:
            desired_qty = target * max_qty
        delta = desired_qty - p.qty
        value = abs(delta) * p.price
        closing = target == 0 and abs(p.qty) > EPS
        if not closing and value < max(lim.min_order_notional,
                                    lim.rebalance_band * lim.max_position_fraction * p.equity):
            return dec  # not worth trading (rebalance band)
        if closing and value < EPS:
            return dec
        side = "buy" if delta > 0 else "sell"
        qty = abs(delta)
        flips = p.qty * (p.qty + delta) < -EPS
        increases = flips or abs(p.qty + delta) > abs(p.qty) + EPS
        if increases:
            # per-order notional cap (only for orders that add exposure)
            cap_qty = lim.max_order_notional / p.price
            if qty > cap_qty + EPS:
                dec.notes.append("order resized %.6f -> %.6f (max_order_notional %.2f)"
                                 % (qty, cap_qty, lim.max_order_notional))
                qty = cap_qty
            if side == "buy":
                spendable = p.cash - lim.min_cash_buffer * p.equity
                new_exposure_qty = qty if p.qty >= 0 else max(0.0, qty - abs(p.qty))
                if spendable <= EPS:
                    self._veto(dec, p.ts, "min_cash_buffer",
                               "cash %.2f is not above the required buffer %.2f" % (
                                   p.cash, lim.min_cash_buffer * p.equity))
                    return dec
                max_qty = spendable / p.price / 1.01  # headroom for fee + slippage
                if new_exposure_qty > max_qty + EPS:
                    dec.notes.append("order resized %.6f -> %.6f (min_cash_buffer)" % (qty, max_qty))
                    qty = max_qty
            if qty * p.price < lim.min_order_notional:
                self._veto(dec, p.ts, "min_order_notional", "order below min_order_notional after resizing")
                return dec
        if increases and self.bar_count < self.cooldown_until:
            self._veto(dec, p.ts, "cooldown", "%s; %d more bar(s) before new entries are allowed" % (
                self.cooldown_reason, self.cooldown_until - self.bar_count))
            return dec
        if p.pending_orders:
            self._veto(dec, p.ts, "order_in_flight", "previous order for %s not filled yet" % p.symbol)
            return dec
        exempt = (not increases)  # reducing exposure is never blocked by rate limits
        if not exempt:
            recent = [t for t in self.recent_order_ts if t > p.ts - 60]
            if len(recent) >= lim.max_orders_per_minute:
                self._veto(dec, p.ts, "max_orders_per_minute",
                           "%d orders in the last 60s (limit %d)" % (len(recent), lim.max_orders_per_minute))
                return dec
            if self.orders_today >= lim.max_orders_per_day:
                self._veto(dec, p.ts, "max_orders_per_day",
                           "%d orders today (limit %d)" % (self.orders_today, lim.max_orders_per_day))
                return dec
        dec.orders.append(Order(make_order_id(p.symbol, p.ts, 0), p.symbol, side, qty,
                                reduce_only=not increases, reason=signal.reason or signal.action, ts=p.ts))
        self._count_order(p.ts)
        return dec


def limits_from_dict(d: Dict[str, Any]) -> RiskLimits:
    return RiskLimits(**d)


def default_limits_dict() -> Dict[str, Any]:
    return asdict(RiskLimits())
