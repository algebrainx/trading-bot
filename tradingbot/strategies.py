"""Strategy interface, registry and built-in example strategies.

A strategy only expresses an OPINION as a target position in [-1, 1]. It never
talks to a broker; the RiskManager decides what (if anything) actually happens.
Strategies see closed bars only: ``ctx.bars[-1]`` is the bar that just closed.
Anything you do with a bar's values is information you really had at its close."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Type

from . import indicators as ind
from .models import Bar, Signal


@dataclass
class StrategyContext:
    symbol: str
    bars: List[Bar]
    closes: List[float]
    highs: List[float]
    lows: List[float]
    ts: int
    price: float
    position_qty: float
    avg_entry: float
    equity: float
    cash: float
    max_position_fraction: float  # risk cap, lets sizing-aware strategies stay inside it

    @property
    def position_fraction(self) -> float:
        """Current position as a fraction of the allowed maximum (the same unit as Signal.target)."""
        cap = self.equity * self.max_position_fraction
        return (self.position_qty * self.price / cap) if cap > 0 else 0.0


class StrategyError(Exception):
    pass


class Strategy:
    name = "base"
    description = ""
    DEFAULT_PARAMS: Dict[str, Any] = {}

    def __init__(self, **params: Any):
        unknown = set(params) - set(self.DEFAULT_PARAMS)
        if unknown:
            raise StrategyError("strategy %r: unknown parameter(s) %s (valid: %s)" % (
                self.name, ", ".join(sorted(unknown)), ", ".join(self.DEFAULT_PARAMS) or "none"))
        self.params = dict(self.DEFAULT_PARAMS)
        for k, v in params.items():
            default = self.DEFAULT_PARAMS[k]
            if isinstance(default, bool):
                if not isinstance(v, bool):
                    raise StrategyError("strategy %r: parameter %s must be true/false" % (self.name, k))
            elif isinstance(default, (int, float)):
                if isinstance(v, bool) or not isinstance(v, (int, float)):
                    raise StrategyError("strategy %r: parameter %s must be a number" % (self.name, k))
                if isinstance(default, int) and float(v) != int(v):
                    raise StrategyError("strategy %r: parameter %s must be an integer" % (self.name, k))
                v = type(default)(v)
            self.params[k] = v
        self.validate()

    def validate(self) -> None:
        pass

    def on_bar(self, ctx: StrategyContext) -> Signal:  # pragma: no cover - interface
        raise NotImplementedError


_REGISTRY: Dict[str, Type[Strategy]] = {}


def register(cls: Type[Strategy]) -> Type[Strategy]:
    if cls.name in _REGISTRY:
        raise ValueError("duplicate strategy name %r" % cls.name)
    _REGISTRY[cls.name] = cls
    return cls


def available() -> Dict[str, Type[Strategy]]:
    return dict(_REGISTRY)


def create(name: str, params: Optional[Dict[str, Any]] = None) -> Strategy:
    if name not in _REGISTRY:
        raise StrategyError("unknown strategy %r (available: %s)" % (name, ", ".join(sorted(_REGISTRY))))
    return _REGISTRY[name](**(params or {}))


@register
class SmaCross(Strategy):
    name = "sma_cross"
    description = "Long while the fast SMA is above the slow SMA, otherwise flat (or short if short=true)."
    DEFAULT_PARAMS = {"fast": 10, "slow": 30, "short": False}

    def validate(self) -> None:
        if not 1 <= self.params["fast"] < self.params["slow"]:
            raise StrategyError("sma_cross: need 1 <= fast < slow")

    def on_bar(self, ctx: StrategyContext) -> Signal:
        f = ind.sma(ctx.closes, self.params["fast"])
        s = ind.sma(ctx.closes, self.params["slow"])
        if f is None or s is None:
            return Signal.hold("warming up")
        if f > s:
            return Signal.buy("fast SMA %.4f > slow SMA %.4f" % (f, s))
        if self.params["short"]:
            return Signal.sell("fast SMA %.4f <= slow SMA %.4f" % (f, s))
        return Signal.flat("fast SMA %.4f <= slow SMA %.4f" % (f, s))


@register
class RsiReversion(Strategy):
    name = "rsi_reversion"
    description = "Buy when RSI is oversold, exit when it recovers above the exit level."
    DEFAULT_PARAMS = {"period": 14, "buy_below": 30.0, "exit_above": 55.0}

    def validate(self) -> None:
        p = self.params
        if p["period"] < 2 or not 0 < p["buy_below"] < p["exit_above"] < 100:
            raise StrategyError("rsi_reversion: need period>=2 and 0 < buy_below < exit_above < 100")

    def on_bar(self, ctx: StrategyContext) -> Signal:
        r = ind.rsi(ctx.closes, self.params["period"])
        if r is None:
            return Signal.hold("warming up")
        if r < self.params["buy_below"]:
            return Signal.buy("RSI %.1f < %.1f" % (r, self.params["buy_below"]))
        if r > self.params["exit_above"]:
            return Signal.flat("RSI %.1f > %.1f" % (r, self.params["exit_above"]))
        return Signal.hold("RSI %.1f in neutral zone" % r)


@register
class DonchianBreakout(Strategy):
    name = "donchian_breakout"
    description = "Long on a close above the prior N-bar high; flat on a close below the prior M-bar low."
    DEFAULT_PARAMS = {"entry": 20, "exit": 10}

    def validate(self) -> None:
        if self.params["entry"] < 2 or self.params["exit"] < 2:
            raise StrategyError("donchian_breakout: entry and exit must be >= 2")

    def on_bar(self, ctx: StrategyContext) -> Signal:
        e, x = self.params["entry"], self.params["exit"]
        if len(ctx.closes) < max(e, x) + 1:
            return Signal.hold("warming up")
        prior_high = ind.highest(ctx.highs[:-1], e)  # excludes the current bar
        prior_low = ind.lowest(ctx.lows[:-1], x)
        if prior_high is not None and ctx.price > prior_high:
            return Signal.buy("close %.4f > %d-bar high %.4f" % (ctx.price, e, prior_high))
        if prior_low is not None and ctx.price < prior_low:
            return Signal.flat("close %.4f < %d-bar low %.4f" % (ctx.price, x, prior_low))
        return Signal.hold("inside channel")


@register
class GridDca(Strategy):
    name = "grid_dca"
    description = ("EXAMPLE ONLY: scale in on dips, scale out on rallies in fixed steps. "
                   "Averaging down can lose a lot in a falling market; not a recommendation.")
    DEFAULT_PARAMS = {"grid_pct": 0.03, "step": 0.2}

    def validate(self) -> None:
        if not 0 < self.params["grid_pct"] < 1 or not 0 < self.params["step"] <= 1:
            raise StrategyError("grid_dca: need 0 < grid_pct < 1 and 0 < step <= 1")

    def on_bar(self, ctx: StrategyContext) -> Signal:
        frac = ctx.position_fraction
        step, g = self.params["step"], self.params["grid_pct"]
        if ctx.position_qty <= 0:
            return Signal(min(step, 1.0), "open first grid level")
        if ctx.price <= ctx.avg_entry * (1 - g) and frac < 1 - 1e-9:
            return Signal(min(1.0, frac + step), "price %.1f%% below average entry" % (g * 100))
        if ctx.price >= ctx.avg_entry * (1 + g):
            return Signal(max(0.0, frac - step), "price %.1f%% above average entry" % (g * 100))
        return Signal.hold("inside grid")


@register
class BollingerMeanRev(Strategy):
    name = "bollinger_meanrev"
    description = "Buy when the close falls below the lower Bollinger Band; exit when it returns to the middle band."
    DEFAULT_PARAMS = {"period": 20, "k": 2.0}

    def validate(self) -> None:
        if self.params["period"] < 2 or not 0 < self.params["k"] <= 10:
            raise StrategyError("bollinger_meanrev: need period >= 2 and 0 < k <= 10")

    def on_bar(self, ctx: StrategyContext) -> Signal:
        bb = ind.bollinger(ctx.closes, self.params["period"], self.params["k"])
        if bb is None:
            return Signal.hold("warming up")
        mid, upper, lower = bb
        if ctx.price < lower:
            return Signal.buy("close %.4f < lower band %.4f" % (ctx.price, lower))
        if ctx.price >= mid:
            return Signal.flat("close %.4f >= middle band %.4f" % (ctx.price, mid))
        return Signal.hold("between lower and middle band")


@register
class MacdMomentum(Strategy):
    name = "macd_momentum"
    description = "Long while the MACD line is above its signal line (positive histogram), otherwise flat."
    DEFAULT_PARAMS = {"fast": 12, "slow": 26, "signal": 9}

    def validate(self) -> None:
        p = self.params
        if not 1 <= p["fast"] < p["slow"] or p["signal"] < 1:
            raise StrategyError("macd_momentum: need 1 <= fast < slow and signal >= 1")

    def on_bar(self, ctx: StrategyContext) -> Signal:
        m = ind.macd(ctx.closes, self.params["fast"], self.params["slow"], self.params["signal"])
        if m is None:
            return Signal.hold("warming up")
        line, sig, hist = m
        if hist > 0:
            return Signal.buy("MACD %.4f > signal %.4f" % (line, sig))
        return Signal.flat("MACD %.4f <= signal %.4f" % (line, sig))
