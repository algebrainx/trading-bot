"""Plain data types shared by every component."""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, Optional


@dataclass(frozen=True)
class Bar:
    """One closed OHLCV candle. ``ts`` is the bar's open time, epoch seconds (UTC)."""

    ts: int
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0


@dataclass
class Signal:
    """A strategy's opinion: a target position in [-1, 1] (fraction of the allowed
    maximum position) or ``None`` for HOLD (keep whatever we have)."""

    target: Optional[float] = None
    reason: str = ""

    def __post_init__(self) -> None:
        if self.target is not None:
            if not isinstance(self.target, (int, float)) or isinstance(self.target, bool):
                raise ValueError("Signal.target must be a number or None")
            if math.isnan(self.target) or not -1.0 <= self.target <= 1.0:
                raise ValueError("Signal.target must be within [-1, 1], got %r" % (self.target,))

    @property
    def action(self) -> str:
        if self.target is None:
            return "HOLD"
        return "BUY" if self.target > 0 else ("SELL" if self.target < 0 else "FLAT")

    @classmethod
    def buy(cls, reason: str = "") -> "Signal":
        return cls(1.0, reason)

    @classmethod
    def sell(cls, reason: str = "") -> "Signal":
        """SELL = go short (-1). Long-only setups clamp this to flat."""
        return cls(-1.0, reason)

    @classmethod
    def flat(cls, reason: str = "") -> "Signal":
        return cls(0.0, reason)

    @classmethod
    def hold(cls, reason: str = "") -> "Signal":
        return cls(None, reason)


@dataclass
class Order:
    id: str
    symbol: str
    side: str  # "buy" | "sell"
    qty: float
    type: str = "market"  # "market" | "limit"
    limit_price: Optional[float] = None
    reduce_only: bool = False
    reason: str = ""
    ts: int = 0  # ts of the bar on whose close the order was created
    age: int = 0  # bars waited (limit orders)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "Order":
        return cls(**d)


@dataclass
class Fill:
    order_id: str
    symbol: str
    side: str
    qty: float
    price: float
    fee: float
    ts: int
    status: str = "filled"  # "filled" | "rejected" | "expired"
    reason: str = ""
    realized: float = 0.0  # gross realized PnL booked by this fill (before fee)

    @property
    def net_pnl(self) -> float:
        """Realized PnL of this fill after its own fee."""
        return self.realized - self.fee

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class Position:
    qty: float = 0.0
    avg_price: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class Portfolio:
    """Read-only snapshot handed to strategies and the risk manager."""

    symbol: str
    ts: int
    price: float
    cash: float
    equity: float
    qty: float
    avg_entry: float
    pending_orders: int = 0
    extras: Dict[str, Any] = field(default_factory=dict)

    @property
    def position_value(self) -> float:
        return self.qty * self.price
