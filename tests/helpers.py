"""Shared test helpers (no third-party packages, no network)."""
import random
import string
import types
from typing import Any, Dict, List, Optional

from tradingbot import logs
from tradingbot.broker import PaperBroker
from tradingbot.engine import Engine
from tradingbot.feeds import DataFeed
from tradingbot.models import Bar, Signal
from tradingbot.risk import RiskLimits, RiskManager
from tradingbot.state import StateStore
from tradingbot.strategies import Strategy

T0 = 1704067200
HOUR = 3600


class SimulatedCrash(Exception):
    pass


def fake_secret(tag: str, n: int = 28) -> str:
    """Runtime-assembled fake credential so no realistic secret is committed."""
    rng = random.Random(tag)
    return tag + "-" + "".join(rng.choice(string.ascii_letters + string.digits) for _ in range(n))


def bars_from_opens(opens: List[float], closes: Optional[List[float]] = None, step: int = HOUR) -> List[Bar]:
    closes = closes or opens
    out = []
    for i, (o, c) in enumerate(zip(opens, closes)):
        out.append(Bar(T0 + i * step, o, max(o, c) * 1.001, min(o, c) * 0.999, c, 100.0))
    return out


def flat_bars(n: int, price: float = 100.0) -> List[Bar]:
    return bars_from_opens([price] * n)


class ListFeed(DataFeed):
    label = "TEST"
    symbol = "SYNTH/USD"
    timeframe_seconds = HOUR

    def __init__(self, bars: List[Bar], crash_at: Optional[int] = None, on_bar=None, warmup: int = 0):
        self._bars = bars
        self.crash_at = crash_at
        self.on_bar = on_bar
        self.warmup = warmup

    def bars(self):
        for i, b in enumerate(self._bars):
            if self.crash_at is not None and i == self.crash_at:
                raise SimulatedCrash("kill -9 at bar %d" % i)
            yield b
            if self.on_bar:
                self.on_bar(i, b)


class ScriptStrategy(Strategy):
    """Returns pre-programmed signals by bar index; records what it was shown."""
    name = "script"
    DEFAULT_PARAMS: Dict[str, Any] = {}

    def __init__(self, script: Dict[int, Signal], default: Optional[Signal] = None):
        self.params = {}
        self.script = script
        self.default = default or Signal.hold("script")
        self.seen: List[int] = []

    def on_bar(self, ctx):
        self.seen.append(len(ctx.bars))
        i = len(self.seen) - 1
        return self.script.get(i, self.default)


class AlwaysLong(Strategy):
    name = "always_long"
    DEFAULT_PARAMS: Dict[str, Any] = {}

    def on_bar(self, ctx):
        return Signal.buy("always")


def make_engine(bars, strategy, limits: Optional[RiskLimits] = None, state_path: Optional[str] = None,
                fee_bps: float = 10.0, slippage_bps: float = 5.0, feed: Optional[ListFeed] = None,
                close_at_end: bool = False, cash: float = 10000.0, **kw) -> Engine:
    limits = limits or RiskLimits(allowed_symbols=["SYNTH/USD"])
    if not limits.allowed_symbols:
        limits.allowed_symbols = ["SYNTH/USD"]
    broker = PaperBroker(cash, fee_bps, slippage_bps, limits.allow_short)
    return Engine("SYNTH/USD", feed or ListFeed(bars), strategy, broker, RiskManager(limits),
                  StateStore(state_path), close_at_end=close_at_end, **kw)


def quiet_logging(log_dir: Optional[str] = None):
    import io
    return logs.setup_logging(log_dir, verbose=False, console=True, stream=io.StringIO())


def make_fake_ccxt(record: Dict[str, Any], n_hist: int = 60, price0: float = 100.0, sandbox_ok: bool = True):
    """A fake `ccxt` module. Records every interaction; never touches the network."""
    record.setdefault("instances", 0)
    record.setdefault("orders", [])
    record.setdefault("configs", [])
    state = {"calls": 0, "quote": 1000.0, "base": 0.0}

    def row(i):
        px = price0 * (1 + 0.004 * i)
        return [(T0 + i * HOUR) * 1000, px, px * 1.002, px * 0.998, px * 1.001, 10.0]

    class fakex:
        def __init__(self, config):
            record["instances"] += 1
            record["configs"].append(dict(config))

        def set_sandbox_mode(self, flag):
            if not sandbox_ok:
                raise RuntimeError("no testnet")
            record["sandbox"] = flag

        def load_markets(self):
            return {}

        def fetch_balance(self):
            return {"USDT": {"free": state["quote"], "total": state["quote"]},
                    "BTC": {"free": state["base"], "total": state["base"]}}

        def fetch_ticker(self, symbol):
            return {"last": price0 * (1 + 0.004 * (n_hist + state["calls"]))}

        def amount_to_precision(self, symbol, amount):
            return "%.6f" % amount

        def create_order(self, symbol, type, side, amount, price=None, params=None):
            last = self.fetch_ticker(symbol)["last"]
            record["orders"].append({"symbol": symbol, "type": type, "side": side, "amount": amount,
                                     "params": dict(params or {}), "price": last})
            sign = 1 if side == "buy" else -1
            state["quote"] -= sign * amount * last
            state["base"] += sign * amount
            return {"filled": amount, "average": last, "status": "closed",
                    "fee": {"cost": amount * last * 0.001, "currency": "USDT"}}

        def fetch_ohlcv(self, symbol, timeframe, limit=None):
            state["calls"] += 1
            n = n_hist + state["calls"] - 1
            return [row(i) for i in range(max(0, n - (limit or n)), n)]

    mod = types.ModuleType("ccxt")
    mod.fakex = fakex
    return mod


def close_logging():
    import logging
    lg = logging.getLogger(logs.LOGGER_NAME)
    for h in list(lg.handlers):
        lg.removeHandler(h)
        h.close()
