"""Pure-python indicators. Each takes a list of floats and returns the value for
the LAST element (or ``None`` while there is not enough data)."""
from __future__ import annotations

import math
from typing import List, Optional, Sequence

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
