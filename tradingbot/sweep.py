"""Parameter sweep: run a strategy over a grid of parameters with an in-sample / out-of-sample split.

Honest-by-construction rules:
  * the grid size is capped (``MAX_GRID_SIZE``) before anything runs; the cap cannot be switched off,
  * the data is split chronologically; the strategy is evaluated on both parts, and the table is ranked by the
    OUT-OF-SAMPLE Sharpe ratio, never by the in-sample numbers,
  * the out-of-sample run sees the in-sample bars only as history (indicator warm-up, nothing is traded there),
    so it never uses future data,
  * every output carries an overfitting warning, because picking the best of many combinations is itself a form of
    fitting to the data."""
from __future__ import annotations

import itertools
import json
import math
import re
import textwrap
from typing import Any, Dict, Iterator, List, Optional, Tuple

from .app import build_engine, build_paper_broker
from .config import Config, ConfigError, validate
from .feeds import DataFeed
from .models import Bar
from .strategies import StrategyError, create

MAX_GRID_SIZE = 200
MIN_SEGMENT_BARS = 30
DEFAULT_SPLIT = 0.7

OVERFIT_WARNING = (
    "OVERFITTING WARNING: %d parameter combinations were tried on the same data. The best row is the best of many "
    "tries, so even its out-of-sample result is optimistically biased (selection bias), and the more combinations "
    "you try the larger that bias becomes. A good number here is not evidence of an edge. Expect live results to "
    "be worse, prefer wide plateaus of similar results over a single sharp peak, and confirm on data that was never "
    "used for any choice.")


class SweepError(Exception):
    pass


# ------------------------------------------------------------------ grid parsing
_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_INT_RE = re.compile(r"^[+-]?\d+$")
_FLOAT_RE = re.compile(r"^[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?$")


def _parse_scalar(text: str, where: str) -> Any:
    t = text.strip()
    if t in ("true", "false"):
        return t == "true"
    if _INT_RE.match(t):
        return int(t)
    if _FLOAT_RE.match(t):
        v = float(t)
        if not math.isfinite(v):
            raise SweepError("%s: %r is not a finite number" % (where, t))
        return v
    raise SweepError("%s: %r is not a number or true/false" % (where, text))


def _expand_range(a: Any, b: Any, step: Any, where: str) -> List[Any]:
    if isinstance(a, bool) or isinstance(b, bool) or isinstance(step, bool):
        raise SweepError("%s: a range needs numbers" % where)
    if step <= 0:
        raise SweepError("%s: step must be > 0" % where)
    if b < a:
        raise SweepError("%s: stop (%s) is below start (%s)" % (where, b, a))
    count_f = math.floor((b - a) / step + 1e-9) + 1
    if not math.isfinite(count_f) or count_f > MAX_GRID_SIZE:
        raise SweepError("%s: range has more than %d values; the grid is capped at %d combinations in total"
                         % (where, MAX_GRID_SIZE, MAX_GRID_SIZE))
    count = int(count_f)
    if all(isinstance(v, int) for v in (a, b, step)):
        return [a + i * step for i in range(count)]
    return [round(a + i * step, 10) for i in range(count)]


def parse_grid(text: str) -> Dict[str, List[Any]]:
    """``"fast=5:20:5,slow=20:60:10,short=true|false"`` -> ``{"fast": [5, 10, 15, 20], ...}``.

    Value forms: ``start:stop:step`` (stop included), ``v1|v2|v3`` or a single value. Raises SweepError."""
    if text is None or not text.strip():
        raise SweepError("--grid is empty (example: --grid \"fast=5:20:5,slow=20:60:10\")")
    grid: Dict[str, List[Any]] = {}
    for item in text.split(","):
        item = item.strip()
        if not item:
            raise SweepError("--grid has an empty entry (stray comma?)")
        name, eq, spec = item.partition("=")
        name, spec = name.strip(), spec.strip()
        if not eq or not name:
            raise SweepError("--grid entry %r must look like name=values" % item)
        if not _NAME_RE.match(name):
            raise SweepError("--grid: %r is not a valid parameter name" % name)
        if name in grid:
            raise SweepError("--grid: parameter %r is given twice" % name)
        if not spec:
            raise SweepError("--grid: parameter %r has no values" % name)
        where = "--grid %s" % name
        if ":" in spec:
            parts = spec.split(":")
            if len(parts) != 3:
                raise SweepError("%s: a range must be start:stop:step, got %r" % (where, spec))
            a, b, s = (_parse_scalar(p, where) for p in parts)
            values = _expand_range(a, b, s, where)
        else:
            values = [_parse_scalar(p, where) for p in spec.split("|")]
            if len({(type(v) is bool, v) for v in values}) != len(values):
                raise SweepError("%s: duplicate values in %r" % (where, spec))
        grid[name] = values
    size = grid_size(grid)
    if size > MAX_GRID_SIZE:
        raise SweepError("grid has %d combinations; the hard cap is %d (more combinations make the best result "
                         "mostly luck). Narrow the ranges or use a larger step." % (size, MAX_GRID_SIZE))
    return grid


def grid_size(grid: Dict[str, List[Any]]) -> int:
    n = 1
    for v in grid.values():
        n *= len(v)
    return n


def combinations(grid: Dict[str, List[Any]]) -> Iterator[Dict[str, Any]]:
    names = list(grid)
    for combo in itertools.product(*(grid[n] for n in names)):
        yield dict(zip(names, combo))


# ------------------------------------------------------------------ split + runs
class SliceFeed(DataFeed):
    """A fixed list of bars; the first ``warmup`` bars are history only (never traded)."""

    def __init__(self, bars: List[Bar], warmup: int, label: str, symbol: str, timeframe_seconds: int):
        self._bars = bars
        self.warmup = warmup
        self.label = label
        self.symbol = symbol
        self.timeframe_seconds = timeframe_seconds

    def bars(self) -> Iterator[Bar]:
        for b in self._bars:
            yield b


def split_index(n_bars: int, split: float) -> int:
    """Number of in-sample bars. Raises SweepError if either side would be too short."""
    if not isinstance(split, (int, float)) or isinstance(split, bool) or not 0.0 < split < 1.0:
        raise SweepError("--split must be strictly between 0 and 1 (e.g. 0.7), got %r" % (split,))
    k = int(round(n_bars * split))
    if k < MIN_SEGMENT_BARS or n_bars - k < MIN_SEGMENT_BARS:
        raise SweepError("not enough data: %d bars with split %.2f leave %d in-sample and %d out-of-sample bars "
                         "(need at least %d each)" % (n_bars, split, k, n_bars - k, MIN_SEGMENT_BARS))
    return k


def _metrics(summary: Dict[str, Any]) -> Dict[str, Any]:
    return {"bars": summary["bars"], "return_pct": summary["total_return_pct"],
            "sharpe": summary["sharpe_annualized"], "max_drawdown_pct": summary["max_drawdown_pct"],
            "fills": summary["fills"], "kill_switch": summary["kill_switch"]}


def run_segment(cfg: Config, bars: List[Bar], warmup: int, label: str, tf_seconds: int) -> Dict[str, Any]:
    feed = SliceFeed(bars, warmup, label, cfg.general.symbol, tf_seconds)
    engine = build_engine(cfg, "backtest", feed, build_paper_broker(cfg), None, close_at_end=True, env={})
    return _metrics(engine.run().summary)


def _with_params(base: Dict[str, Any], strategy: str, params: Dict[str, Any]) -> Config:
    d = json.loads(json.dumps(base))
    d["strategy"]["name"] = strategy
    d["strategy"]["params"] = dict(d["strategy"].get("params", {}), **params)
    return validate(d)


def _sort_key(row: Dict[str, Any]) -> Tuple[Any, ...]:
    s = row["oos"]["sharpe"]
    return (s is None, -(s if s is not None else 0.0), -row["oos"]["return_pct"],
            json.dumps(row["params"], sort_keys=True))


def run_sweep(cfg: Config, bars: List[Bar], grid: Dict[str, List[Any]], split: float = DEFAULT_SPLIT,
              tf_seconds: int = 3600, data_label: str = "") -> Dict[str, Any]:
    """Run every grid combination on the in-sample and out-of-sample part. Pure function of its inputs."""
    size = grid_size(grid)
    if size > MAX_GRID_SIZE:  # defence in depth: also callers that skip parse_grid
        raise SweepError("grid has %d combinations; the hard cap is %d" % (size, MAX_GRID_SIZE))
    k = split_index(len(bars), split)
    base = cfg.as_dict()
    strategy = cfg.strategy.name
    is_bars = bars[:k]
    results: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    for params in combinations(grid):
        try:
            c = _with_params(base, strategy, params)
            create(strategy, c.strategy.params)  # fail fast on invalid combinations (e.g. fast >= slow)
        except (StrategyError, ConfigError) as exc:
            skipped.append({"params": params, "reason": str(exc)})
            continue
        ins = run_segment(c, is_bars, 0, data_label + " [in-sample]", tf_seconds)
        oos = run_segment(c, bars, k, data_label + " [out-of-sample]", tf_seconds)  # in-sample bars = warm-up only
        results.append({"params": params, "in_sample": ins, "oos": oos})
    if not results:
        raise SweepError("every combination in the grid is invalid for strategy %r (first problem: %s)" % (
            strategy, skipped[0]["reason"] if skipped else "none"))
    results.sort(key=_sort_key)
    for i, r in enumerate(results, 1):
        r["rank_oos"] = i
    best_is = sorted(results, key=lambda r: (r["in_sample"]["sharpe"] is None,
                                             -(r["in_sample"]["sharpe"] or 0.0),
                                             json.dumps(r["params"], sort_keys=True)))[0]
    return {
        "strategy": strategy,
        "data": data_label,
        "synthetic_data": data_label.startswith("SYNTHETIC"),
        "grid": grid,
        "grid_size": size,
        "combinations_run": len(results),
        "combinations_skipped": skipped,
        "split": {"fraction": split, "in_sample_bars": k, "out_of_sample_bars": len(bars) - k,
                  "in_sample_from_ts": bars[0].ts, "in_sample_to_ts": bars[k - 1].ts,
                  "out_of_sample_from_ts": bars[k].ts, "out_of_sample_to_ts": bars[-1].ts},
        "best_in_sample": {"params": best_is["params"], "oos_rank": best_is["rank_oos"]},
        "warning": OVERFIT_WARNING % len(results),
        "results": results,
    }


# ------------------------------------------------------------------ output
def _fmt_params(params: Dict[str, Any]) -> str:
    return " ".join("%s=%s" % (k, json.dumps(v)) for k, v in params.items())


def _sharpe(v: Optional[float]) -> str:
    return "n/a" if v is None else "%.2f" % v


def format_table(result: Dict[str, Any], top: int = 20) -> str:
    sp = result["split"]
    lines = ["== Parameter sweep: %s on %s ==" % (result["strategy"],
                                                  "SYNTHETIC data - not a real market" if result["synthetic_data"]
                                                  else result["data"]),
             "  grid %s = %d combinations (%d run, %d skipped as invalid)" % (
                 json.dumps(result["grid"], sort_keys=True), result["grid_size"], result["combinations_run"],
                 len(result["combinations_skipped"])),
             "  split %.0f%% / %.0f%%: %d in-sample bars, %d out-of-sample bars (sorted by OUT-OF-SAMPLE Sharpe)" % (
                 sp["fraction"] * 100, (1 - sp["fraction"]) * 100, sp["in_sample_bars"], sp["out_of_sample_bars"]),
             ""]
    head = "%4s  %-28s %9s %9s %9s %9s %9s %6s" % ("rank", "params", "IS sharpe", "OOS sharp", "IS ret %",
                                                    "OOS ret %", "OOS DD %", "fills")
    lines.append(head)
    lines.append("-" * len(head))
    for r in result["results"][:max(1, top)]:
        i, o = r["in_sample"], r["oos"]
        lines.append("%4d  %-28s %9s %9s %+9.2f %+9.2f %9.2f %6d" % (
            r["rank_oos"], _fmt_params(r["params"])[:28], _sharpe(i["sharpe"]), _sharpe(o["sharpe"]),
            i["return_pct"], o["return_pct"], o["max_drawdown_pct"], o["fills"]))
    if len(result["results"]) > top:
        lines.append("  ... %d more rows (use --top or --json)" % (len(result["results"]) - top))
    b = result["best_in_sample"]
    lines += ["", "  Best in-sample combination (%s) ranks #%d of %d out-of-sample." % (
        _fmt_params(b["params"]), b["oos_rank"], result["combinations_run"])]
    halted = sum(1 for r in result["results"] if r["in_sample"]["kill_switch"] or r["oos"]["kill_switch"])
    if halted:
        lines.append("  %d of %d combinations were stopped early by the kill switch in at least one segment."
                     % (halted, result["combinations_run"]))
    lines += [""] + textwrap.wrap(result["warning"], 100, initial_indent="  ", subsequent_indent="  ")
    if sp["out_of_sample_bars"] < 100:
        lines.append("  NOTE: only %d out-of-sample bars; those numbers are very noisy." % sp["out_of_sample_bars"])
    return "\n".join(lines)
