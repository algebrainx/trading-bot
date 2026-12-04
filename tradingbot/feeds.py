"""Data feeds. A feed yields CLOSED bars one at a time, oldest first."""
from __future__ import annotations

import csv
import math
import os
import random
import time
from datetime import datetime, timezone
from typing import Any, Callable, Iterator, List, Optional

from .models import Bar

TIMEFRAMES = {"1m": 60, "5m": 300, "15m": 900, "30m": 1800, "1h": 3600, "2h": 7200,
              "4h": 14400, "1d": 86400}


def timeframe_seconds(tf: str) -> int:
    if tf not in TIMEFRAMES:
        raise ValueError("unsupported timeframe %r (use one of: %s)" % (tf, ", ".join(TIMEFRAMES)))
    return TIMEFRAMES[tf]


class FeedError(Exception):
    pass


class DataFeed:
    """Interface. ``warmup`` = number of leading bars that are history only (never traded)."""

    label = "FEED"
    symbol = ""
    timeframe_seconds = 3600
    warmup = 0

    def bars(self) -> Iterator[Bar]:  # pragma: no cover - interface
        raise NotImplementedError


def _validate_bar(b: Bar, where: str) -> None:
    vals = (b.open, b.high, b.low, b.close, b.volume)
    if any(not math.isfinite(v) for v in vals):
        raise FeedError("%s: non-finite value" % where)
    if min(b.open, b.high, b.low, b.close) <= 0:
        raise FeedError("%s: prices must be > 0" % where)
    if b.high < max(b.open, b.close, b.low) - 1e-12 or b.low > min(b.open, b.close, b.high) + 1e-12:
        raise FeedError("%s: inconsistent OHLC (high/low do not bracket open/close)" % where)


def _parse_ts(raw: str, where: str) -> int:
    raw = raw.strip()
    try:
        v = float(raw)
        if v > 1e11:  # milliseconds
            v /= 1000.0
        return int(v)
    except ValueError:
        pass
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        raise FeedError("%s: cannot parse timestamp %r" % (where, raw))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp())


class CsvReplayFeed(DataFeed):
    """Replays an OHLCV CSV bar by bar as if it were live.

    Header (case-insensitive): timestamp|ts|time|date, open, high, low, close[, volume]."""

    def __init__(self, path: str, symbol: str, timeframe: str = "1h", delay: float = 0.0,
                 sleep: Callable[[float], None] = time.sleep):
        self.path = path
        self.symbol = symbol
        self.timeframe_seconds = timeframe_seconds(timeframe)
        self.delay = delay
        self._sleep = sleep
        self.label = "CSV:" + os.path.basename(path)

    def load(self) -> List[Bar]:
        if not os.path.isfile(self.path):
            raise FeedError("CSV file not found: %s" % self.path)
        out: List[Bar] = []
        with open(self.path, "r", encoding="utf-8-sig", newline="") as fh:
            reader = csv.reader(fh)
            try:
                header = [h.strip().lower() for h in next(reader)]
            except StopIteration:
                raise FeedError("CSV is empty: %s" % self.path)
            tcol = next((header.index(n) for n in ("timestamp", "ts", "time", "date") if n in header), None)
            if tcol is None:
                raise FeedError("CSV needs a timestamp column (timestamp/ts/time/date)")
            cols = {}
            for n in ("open", "high", "low", "close"):
                if n not in header:
                    raise FeedError("CSV is missing column %r" % n)
                cols[n] = header.index(n)
            vcol = header.index("volume") if "volume" in header else None
            last = None
            for i, row in enumerate(reader, start=2):
                if not row or all(not c.strip() for c in row):
                    continue
                where = "%s line %d" % (os.path.basename(self.path), i)
                try:
                    b = Bar(
                        _parse_ts(row[tcol], where),
                        float(row[cols["open"]]), float(row[cols["high"]]),
                        float(row[cols["low"]]), float(row[cols["close"]]),
                        float(row[vcol]) if vcol is not None and row[vcol].strip() else 0.0,
                    )
                except (ValueError, IndexError) as exc:
                    raise FeedError("%s: %s" % (where, exc))
                _validate_bar(b, where)
                if last is not None and b.ts <= last:
                    raise FeedError("%s: timestamps must be strictly increasing" % where)
                last = b.ts
                out.append(b)
        if not out:
            raise FeedError("CSV has no data rows: %s" % self.path)
        return out

    def bars(self) -> Iterator[Bar]:
        for b in self.load():
            yield b
            if self.delay:
                self._sleep(self.delay)


# (name, drift per bar, volatility per bar, mean-reversion strength)
REGIMES = [
    ("bull", 0.0006, 0.008, 0.0),
    ("bear", -0.0006, 0.010, 0.0),
    ("chop", 0.0, 0.006, 0.08),
    ("volatile", 0.0, 0.020, 0.0),
]
SYNTH_START_TS = 1704067200  # 2024-01-01T00:00:00Z


class SyntheticFeed(DataFeed):
    """Seeded random walk with regime switches. NOT real market data."""

    def __init__(self, symbol: str = "SYNTH/USD", timeframe: str = "1h", seed: int = 42,
                 n_bars: int = 2000, start_price: float = 100.0, delay: float = 0.0,
                 sleep: Callable[[float], None] = time.sleep):
        self.symbol = symbol
        self.timeframe_seconds = timeframe_seconds(timeframe)
        self.seed = seed
        self.n_bars = n_bars
        self.start_price = start_price
        self.delay = delay
        self._sleep = sleep
        self.label = "SYNTHETIC(seed=%d)" % seed

    def generate(self) -> List[Bar]:
        rng = random.Random(self.seed)
        bars: List[Bar] = []
        price = self.start_price
        anchor = price
        ts = SYNTH_START_TS
        left = 0
        drift = sigma = rev = 0.0
        while len(bars) < self.n_bars:
            if left <= 0:
                _, drift, sigma, rev = rng.choice(REGIMES)
                left = rng.randint(80, 400)
                anchor = price
            left -= 1
            o = price
            ret = drift + rev * (math.log(anchor / o)) + rng.gauss(0.0, sigma)
            c = o * math.exp(ret)
            wick = abs(rng.gauss(0.0, sigma)) * 0.6
            hi = max(o, c) * math.exp(wick * rng.random())
            lo = min(o, c) * math.exp(-wick * rng.random())
            bars.append(Bar(ts, round(o, 6), round(hi, 6), round(lo, 6), round(c, 6),
                            round(rng.uniform(50, 500), 2)))
            price = c
            ts += self.timeframe_seconds
        return bars

    def bars(self) -> Iterator[Bar]:
        for b in self.generate():
            yield b
            if self.delay:
                self._sleep(self.delay)


def write_csv(path: str, bars: List[Bar]) -> None:
    d = os.path.dirname(os.path.abspath(path))
    os.makedirs(d, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh, lineterminator="\n")
        w.writerow(["timestamp", "open", "high", "low", "close", "volume"])
        for b in bars:
            w.writerow([b.ts, b.open, b.high, b.low, b.close, b.volume])


class CcxtFeed(DataFeed):
    """Public market data through ccxt (optional dependency, imported lazily).
    Never uses API keys. The newest (still forming) candle is never yielded."""

    def __init__(self, exchange_id: str, symbol: str, timeframe: str = "1h", sandbox: bool = True,
                 poll_seconds: float = 0.0, history: int = 200, ccxt_module: Any = None,
                 sleep: Callable[[float], None] = time.sleep,
                 should_stop: Callable[[], bool] = lambda: False, max_polls: Optional[int] = None):
        self.exchange_id = exchange_id
        self.symbol = symbol
        self.timeframe = timeframe
        self.timeframe_seconds = timeframe_seconds(timeframe)
        self.sandbox = sandbox
        self.poll_seconds = poll_seconds or max(5.0, self.timeframe_seconds / 12.0)
        self.history = history
        self.warmup = 0  # set after the first fetch
        self._ccxt = ccxt_module
        self._sleep = sleep
        self.should_stop = should_stop
        self.max_polls = max_polls
        self.label = "CCXT:%s%s" % (exchange_id, "(sandbox)" if sandbox else "")

    def _exchange(self) -> Any:
        ccxt = self._ccxt
        if ccxt is None:
            try:
                import ccxt  # type: ignore
            except ImportError:
                raise FeedError("ccxt is not installed. Install it with `pip install ccxt` "
                                "to use data.source = \"ccxt\".")
        cls = getattr(ccxt, self.exchange_id, None)
        if cls is None:
            raise FeedError("ccxt has no exchange %r" % self.exchange_id)
        ex = cls({"enableRateLimit": True})  # no credentials: public data only
        if self.sandbox:
            try:
                ex.set_sandbox_mode(True)
            except Exception as exc:
                raise FeedError("exchange %s has no sandbox/testnet: %s" % (self.exchange_id, exc))
        return ex

    @staticmethod
    def _to_bars(rows: List[List[float]]) -> List[Bar]:
        return [Bar(int(r[0] // 1000), float(r[1]), float(r[2]), float(r[3]), float(r[4]),
                    float(r[5]) if len(r) > 5 and r[5] is not None else 0.0) for r in rows]

    def bars(self) -> Iterator[Bar]:
        ex = self._exchange()
        rows = ex.fetch_ohlcv(self.symbol, self.timeframe, limit=self.history)
        hist = self._to_bars(rows)[:-1]  # drop the forming candle
        self.warmup = len(hist)
        last = hist[-1].ts if hist else -1
        for b in hist:
            yield b
        polls = 0
        while not self.should_stop():
            if self.max_polls is not None and polls >= self.max_polls:
                return
            polls += 1
            waited = 0.0
            while waited < self.poll_seconds and not self.should_stop():
                step = min(1.0, self.poll_seconds - waited)
                self._sleep(step)
                waited += step
            if self.should_stop():
                return
            fresh = self._to_bars(ex.fetch_ohlcv(self.symbol, self.timeframe, limit=5))[:-1]
            for b in fresh:
                if b.ts > last:
                    last = b.ts
                    yield b
