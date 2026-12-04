"""Pure-python indicators. Each takes a list of floats and returns the value for
the LAST element (or ``None`` while there is not enough data)."""
from __future__ import annotations

import math
from typing import List, Optional, Sequence, Tuple

MACD_WINDOW_FACTOR = 5  # MACD EMAs are seeded on the last 5*(slow+signal) values (history-length independent)
ATR_WINDOW_FACTOR = 5  # Wilder smoothing is seeded on the last 5*n+1 bars (history-length independent)
RSI_WINDOW_FACTOR = 5  # Wilder smoothing is seeded on the last 5*n+1 values (history-length independent)


def _check(n: int) -> None:
    if not isinstance(n, int) or n <= 0:
        raise ValueError("period must be a positive integer")


def sma(values: Sequence[float], n: int) -> Optional[float]:
    _check(n)
    if len(values) < n:
        return None
    return sum(values[-n:]) / n


def ema_series(values: Sequence[float], n: int) -> List[float]:
    """EMA seeded with the SMA of the first n values; returns len(values)-n+1 points."""
    _check(n)
    if len(values) < n:
        return []
    k = 2.0 / (n + 1)
    e = sum(values[:n]) / n
    out = [e]
    for v in values[n:]:
        e = v * k + e * (1 - k)
        out.append(e)
    return out


def ema(values: Sequence[float], n: int) -> Optional[float]:
    s = ema_series(values, n)
    return s[-1] if s else None


def highest(values: Sequence[float], n: int) -> Optional[float]:
    _check(n)
    return max(values[-n:]) if len(values) >= n else None


def lowest(values: Sequence[float], n: int) -> Optional[float]:
    _check(n)
    return min(values[-n:]) if len(values) >= n else None


def stdev(values: Sequence[float], n: int) -> Optional[float]:
    """Sample standard deviation of the last n values."""
    _check(n)
    if n < 2 or len(values) < n:
        return None
    w = values[-n:]
    m = sum(w) / n
    return math.sqrt(sum((x - m) ** 2 for x in w) / (n - 1))


def rsi(values: Sequence[float], n: int = 14) -> Optional[float]:
    """Wilder's RSI over the last ``RSI_WINDOW_FACTOR*n+1`` values."""
    _check(n)
    if len(values) < n + 1:
        return None
    w = values[-(RSI_WINDOW_FACTOR * n + 1):]
    deltas = [w[i] - w[i - 1] for i in range(1, len(w))]
    gains = [max(d, 0.0) for d in deltas]
    losses = [max(-d, 0.0) for d in deltas]
    ag = sum(gains[:n]) / n
    al = sum(losses[:n]) / n
    for g, l in zip(gains[n:], losses[n:]):
        ag = (ag * (n - 1) + g) / n
        al = (al * (n - 1) + l) / n
    if al == 0:
        return 50.0 if ag == 0 else 100.0
    rs = ag / al
    return 100.0 - 100.0 / (1.0 + rs)


def bollinger(values: Sequence[float], n: int = 20, k: float = 2.0) -> Optional[Tuple[float, float, float]]:
    """Bollinger Bands over the last n values: ``(middle, upper, lower)``.

    middle = SMA(n); bands = middle +- k * population standard deviation (the usual definition)."""
    _check(n)
    if n < 2 or k <= 0:
        raise ValueError("bollinger needs n >= 2 and k > 0")
    if len(values) < n:
        return None
    w = values[-n:]
    mid = sum(w) / n
    sd = math.sqrt(sum((x - mid) ** 2 for x in w) / n)
    return mid, mid + k * sd, mid - k * sd


def macd(values: Sequence[float], fast: int = 12, slow: int = 26,
         signal: int = 9) -> Optional[Tuple[float, float, float]]:
    """MACD for the last value: ``(macd_line, signal_line, histogram)``.

    macd_line = EMA(fast) - EMA(slow); signal_line = EMA(signal) of the macd line; histogram = macd - signal.
    Returns None until slow + signal - 1 values exist. Uses at most the last
    ``MACD_WINDOW_FACTOR*(slow+signal)`` values so the result does not depend on how much history is kept."""
    _check(fast)
    _check(slow)
    _check(signal)
    if fast >= slow:
        raise ValueError("macd needs fast < slow")
    if len(values) < slow + signal - 1:
        return None
    w = values[-(MACD_WINDOW_FACTOR * (slow + signal)):]
    ef = ema_series(w, fast)   # ef[i] belongs to w[fast-1+i]
    es = ema_series(w, slow)   # es[i] belongs to w[slow-1+i]
    offset = slow - fast
    line = [ef[offset + i] - es[i] for i in range(len(es))]
    sig = ema_series(line, signal)
    if not sig:
        return None
    return line[-1], sig[-1], line[-1] - sig[-1]


def atr(highs: Sequence[float], lows: Sequence[float], closes: Sequence[float], n: int = 14) -> Optional[float]:
    """Average True Range (Wilder) for the last bar, over the last ``ATR_WINDOW_FACTOR*n+1`` bars.

    True range = max(high - low, |high - previous close|, |low - previous close|). The first n true ranges
    seed the average (plain mean), later ones are smoothed as (prev*(n-1) + tr) / n. Needs n+1 bars."""
    _check(n)
    if not len(highs) == len(lows) == len(closes):
        raise ValueError("highs, lows and closes must have the same length")
    if len(closes) < n + 1:
        return None
    m = ATR_WINDOW_FACTOR * n + 1
    h, l, c = highs[-m:], lows[-m:], closes[-m:]
    trs = [max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1])) for i in range(1, len(c))]
    a = sum(trs[:n]) / n
    for tr in trs[n:]:
        a = (a * (n - 1) + tr) / n
    return a
