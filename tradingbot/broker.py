"""Broker interface and the PaperBroker simulator.

Execution model (deliberately simple and pessimistic about timing):
  * An order created on the CLOSE of bar t is queued by ``submit`` and filled by
    ``advance`` on bar t+1 at that bar's OPEN. A strategy can therefore never
    trade on a price it could not have known (no lookahead).
  * Market buys fill at open*(1+slippage), sells at open*(1-slippage); fee is
    ``fee_bps`` of notional. No partial fills, no market impact, no margin or
    borrow costs, no funding. Limit orders fill at the limit (or the open if
    better) when the bar's range touches it, otherwise expire after ``ttl_bars``.
  * Orders that cannot be afforded, or that would open a short while shorting
    is disabled, are REJECTED (Fill.status == "rejected"), never silently altered.
"""
from __future__ import annotations

import math
from typing import Any, Dict, List, Optional

from .models import Bar, Fill, Order, Position

EPS = 1e-9
MAX_SEEN_IDS = 20000


class BrokerError(Exception):
    pass


class Broker:
    """Interface shared by PaperBroker and the experimental live adapter."""

    def submit(self, order: Order) -> Optional[Fill]:  # pragma: no cover - interface
        """Queue/send an order. Returns a Fill only if it executed immediately;
        otherwise fills are delivered by ``advance``. Duplicate ids are ignored."""
        raise NotImplementedError

    def advance(self, symbol: str, bar: Bar) -> List[Fill]:  # pragma: no cover - interface
        raise NotImplementedError

    def position(self, symbol: str) -> Position:  # pragma: no cover
        raise NotImplementedError

    def positions(self) -> Dict[str, Position]:  # pragma: no cover
        raise NotImplementedError

    @property
    def cash(self) -> float:  # pragma: no cover
        raise NotImplementedError

    def equity(self, prices: Optional[Dict[str, float]] = None) -> float:  # pragma: no cover
        raise NotImplementedError

    def pending_count(self, symbol: str) -> int:  # pragma: no cover
        raise NotImplementedError

    def has_order(self, order_id: str) -> bool:  # pragma: no cover
        raise NotImplementedError

    def has_order_prefix(self, prefix: str) -> bool:  # pragma: no cover
        raise NotImplementedError

    def to_dict(self) -> Dict[str, Any]:  # pragma: no cover
        raise NotImplementedError

    def load_dict(self, d: Dict[str, Any]) -> None:  # pragma: no cover
        raise NotImplementedError


class PaperBroker(Broker):
    def __init__(self, initial_cash: float = 10000.0, fee_bps: float = 10.0, slippage_bps: float = 5.0,
                 allow_short: bool = False, ttl_bars: int = 5):
        if initial_cash <= 0 or fee_bps < 0 or slippage_bps < 0:
            raise BrokerError("initial_cash must be > 0 and fee/slippage >= 0")
        self.initial_cash = float(initial_cash)
        self.fee_bps = float(fee_bps)
        self.slippage_bps = float(slippage_bps)
        self.allow_short = allow_short
        self.ttl_bars = ttl_bars
        self._cash = float(initial_cash)
        self._positions: Dict[str, Position] = {}
        self._pending: List[Order] = []
        self._seen: List[str] = []
        self._seen_set = set()
        self.fees_paid = 0.0
        self.realized = 0.0  # gross realized PnL (before fees)
        self.fill_count = 0
        self.duplicates_ignored = 0
        self.last_prices: Dict[str, float] = {}

    # ---- interface ---------------------------------------------------
    @property
    def cash(self) -> float:
        return self._cash

    def position(self, symbol: str) -> Position:
        p = self._positions.get(symbol)
        return Position(p.qty, p.avg_price) if p else Position()

    def positions(self) -> Dict[str, Position]:
        return {s: Position(p.qty, p.avg_price) for s, p in self._positions.items()}

    def pending_count(self, symbol: str) -> int:
        return sum(1 for o in self._pending if o.symbol == symbol)

    def has_order(self, order_id: str) -> bool:
        return order_id in self._seen_set

    def has_order_prefix(self, prefix: str) -> bool:
        return any(s.startswith(prefix) for s in self._seen)

    def equity(self, prices: Optional[Dict[str, float]] = None) -> float:
        px = dict(self.last_prices)
        if prices:
            px.update(prices)
        total = self._cash
        for sym, p in self._positions.items():
            total += p.qty * px.get(sym, p.avg_price)
        return total

    def unrealized(self, prices: Optional[Dict[str, float]] = None) -> float:
        px = dict(self.last_prices)
        if prices:
            px.update(prices)
        return sum((px.get(s, p.avg_price) - p.avg_price) * p.qty for s, p in self._positions.items())

    def submit(self, order: Order) -> Optional[Fill]:
        if order.id in self._seen_set:
            self.duplicates_ignored += 1
            return None
        if order.side not in ("buy", "sell") or order.type not in ("market", "limit"):
            raise BrokerError("bad order side/type")
        if not (isinstance(order.qty, (int, float)) and math.isfinite(order.qty) and order.qty > 0):
            raise BrokerError("order qty must be a positive finite number")
        if order.type == "limit" and not (order.limit_price and order.limit_price > 0):
            raise BrokerError("limit order needs a positive limit_price")
        self._remember(order.id)
        self._pending.append(order)
        return None

    def advance(self, symbol: str, bar: Bar) -> List[Fill]:
        """Process the new bar: fill queued orders at its open, then mark to its close."""
        fills: List[Fill] = []
        still: List[Order] = []
        for o in self._pending:
            if o.symbol != symbol or o.ts >= bar.ts:
                # other symbol, or created on/after this bar's close: can only fill on a LATER bar
                still.append(o)
                continue
            ref = self._fill_price(o, bar)
            if ref is None:
                o.age += 1
                if o.age >= self.ttl_bars:
                    fills.append(Fill(o.id, o.symbol, o.side, o.qty, 0.0, 0.0, bar.ts, "expired",
                                      "limit not reached within %d bars" % self.ttl_bars))
                else:
                    still.append(o)
                continue
            fills.append(self._execute(o, ref, bar.ts))
        self._pending = still
        self.last_prices[symbol] = bar.close
        return fills

    # ---- internals ---------------------------------------------------
    def _remember(self, order_id: str) -> None:
        self._seen.append(order_id)
        self._seen_set.add(order_id)
        if len(self._seen) > MAX_SEEN_IDS:
            for old in self._seen[:1000]:
                self._seen_set.discard(old)
            del self._seen[:1000]

    def _fill_price(self, o: Order, bar: Bar) -> Optional[float]:
        if o.type == "market":
            slip = self.slippage_bps / 1e4
            return bar.open * (1 + slip) if o.side == "buy" else bar.open * (1 - slip)
        lp = o.limit_price
        assert lp is not None
        if o.side == "buy":
            if bar.open <= lp:
                return bar.open
            return lp if bar.low <= lp else None
        if bar.open >= lp:
            return bar.open
        return lp if bar.high >= lp else None

    def _reject(self, o: Order, ts: int, why: str) -> Fill:
        return Fill(o.id, o.symbol, o.side, o.qty, 0.0, 0.0, ts, "rejected", why)

    def _execute(self, o: Order, price: float, ts: int) -> Fill:
        pos = self._positions.get(o.symbol) or Position()
        qty = o.qty
        signed_pos = pos.qty
        if o.reduce_only:
            reducing = (o.side == "sell" and signed_pos > EPS) or (o.side == "buy" and signed_pos < -EPS)
            if not reducing:
                return self._reject(o, ts, "reduce_only order has nothing to reduce")
            qty = min(qty, abs(signed_pos))
        if o.side == "sell" and not self.allow_short and qty > signed_pos + 1e-9:
            return self._reject(o, ts, "short selling disabled (qty %.8f > position %.8f)" % (qty, signed_pos))
        if o.side == "sell" and not self.allow_short:
            qty = min(qty, signed_pos)  # absorb float dust
        notional = qty * price
        fee = notional * self.fee_bps / 1e4
        signed = qty if o.side == "buy" else -qty
        if o.side == "buy" and notional + fee > self._cash + 1e-9:
            return self._reject(o, ts, "insufficient cash (need %.2f, have %.2f)" % (notional + fee, self._cash))
        realized = 0.0
        if abs(pos.qty) < EPS or pos.qty * signed > 0:
            total = abs(pos.qty) + qty
            new_avg = (abs(pos.qty) * pos.avg_price + qty * price) / total
            new_qty = pos.qty + signed
        else:
            closed = min(qty, abs(pos.qty))
            direction = 1.0 if pos.qty > 0 else -1.0
            realized = closed * (price - pos.avg_price) * direction
            new_qty = pos.qty + signed
            new_avg = pos.avg_price if abs(new_qty) > EPS and pos.qty * new_qty > 0 else price
        if abs(new_qty) < 1e-12:
            self._positions.pop(o.symbol, None)
        else:
            self._positions[o.symbol] = Position(new_qty, new_avg)
        self._cash += -signed * price - fee
        self.fees_paid += fee
        self.realized += realized
        self.fill_count += 1
        return Fill(o.id, o.symbol, o.side, qty, price, fee, ts, "filled", o.reason, realized)

    # ---- persistence -------------------------------------------------
    def to_dict(self) -> Dict[str, Any]:
        return {
            "initial_cash": self.initial_cash, "cash": self._cash,
            "positions": {s: p.to_dict() for s, p in self._positions.items()},
            "pending": [o.to_dict() for o in self._pending],
            "seen_ids": list(self._seen), "fees_paid": self.fees_paid, "realized": self.realized,
            "fill_count": self.fill_count, "duplicates_ignored": self.duplicates_ignored,
            "last_prices": dict(self.last_prices),
        }

    def load_dict(self, d: Dict[str, Any]) -> None:
        self.initial_cash = float(d["initial_cash"])
        self._cash = float(d["cash"])
        self._positions = {s: Position(**p) for s, p in d.get("positions", {}).items()}
        self._pending = [Order.from_dict(o) for o in d.get("pending", [])]
        self._seen = list(d.get("seen_ids", []))
        self._seen_set = set(self._seen)
        self.fees_paid = float(d.get("fees_paid", 0.0))
        self.realized = float(d.get("realized", 0.0))
        self.fill_count = int(d.get("fill_count", 0))
        self.duplicates_ignored = int(d.get("duplicates_ignored", 0))
        self.last_prices = {k: float(v) for k, v in d.get("last_prices", {}).items()}
