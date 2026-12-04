"""Configuration: TOML (tomllib on 3.11+, strict fallback parser otherwise) or JSON,
validated with explicit, human-readable errors. Unknown keys are errors."""
from __future__ import annotations

import difflib
import json
import os
import re
from typing import Any, Dict, List, Optional

from .feeds import TIMEFRAMES
from .risk import RiskLimits, default_limits_dict
from .strategies import available

try:  # Python 3.11+
    import tomllib as _tomllib  # type: ignore
except ImportError:  # pragma: no cover - depends on interpreter
    _tomllib = None


class ConfigError(Exception):
    def __init__(self, problems: List[str]):
        self.problems = problems
        super().__init__("invalid configuration:\n  - " + "\n  - ".join(problems))


DEFAULTS: Dict[str, Dict[str, Any]] = {
    "general": {"symbol": "SYNTH/USD", "timeframe": "1h", "state_path": "state/paper-state.json",
                "log_dir": "logs", "history_limit": 2000, "heartbeat_bars": 24},
    "data": {"source": "synthetic", "csv_path": "", "seed": 42, "bars": 2000, "start_price": 100.0,
             "exchange": "binance", "poll_seconds": 0.0},
    "strategy": {"name": "sma_cross", "params": {}},
    "paper": {"initial_cash": 10000.0, "fee_bps": 10.0, "slippage_bps": 5.0, "limit_ttl_bars": 5},
    "risk": default_limits_dict(),
    "live": {"enabled": False, "exchange": "binance", "max_order_notional": 25.0, "confirm_phrase": "",
             "state_path": "state/live-state.json"},
    "notify": {"enabled": False, "on_fills": False, "webhook_url_env": "TRADINGBOT_WEBHOOK_URL",
               "telegram_token_env": "TRADINGBOT_TELEGRAM_TOKEN",
               "telegram_chat_id_env": "TRADINGBOT_TELEGRAM_CHAT_ID",
               "telegram_api_base": "https://api.telegram.org", "timeout_seconds": 5.0},
}

# kind: pos (>0), nonneg (>=0), frac (0<x<=1), frac0 (0<=x<=1), posint, nonnegint, str, nestr, bool, list_str
RULES: Dict[str, Dict[str, str]] = {
    "general": {"symbol": "nestr", "timeframe": "enum", "state_path": "nestr", "log_dir": "nestr",
                "history_limit": "posint", "heartbeat_bars": "posint"},
    "data": {"source": "enum", "csv_path": "str", "seed": "int", "bars": "posint", "start_price": "pos",
             "exchange": "nestr", "poll_seconds": "nonneg"},
    "strategy": {"name": "nestr", "params": "table"},
    "paper": {"initial_cash": "pos", "fee_bps": "nonneg", "slippage_bps": "nonneg", "limit_ttl_bars": "posint"},
    "risk": {"max_position_fraction": "frac", "max_order_notional": "pos", "stop_loss": "frac0",
             "take_profit": "frac0", "daily_loss_limit": "frac0", "max_drawdown": "frac0",
             "max_orders_per_minute": "posint", "max_orders_per_day": "posint",
             "min_cash_buffer": "frac0", "min_order_notional": "nonneg", "rebalance_band": "frac0",
             "allow_short": "bool", "allowed_symbols": "list_str",
             "sizing_mode": "enum", "risk_per_trade": "frac", "atr_period": "posint", "atr_stop_mult": "pos",
             "trailing_stop": "frac0", "trailing_atr_mult": "nonneg",
             "loss_streak_limit": "nonnegint", "cooldown_on_stop_out": "bool", "cooldown_bars": "posint"},
    "live": {"enabled": "bool", "exchange": "nestr", "max_order_notional": "pos", "confirm_phrase": "str",
             "state_path": "nestr"},
    "notify": {"enabled": "bool", "on_fills": "bool", "webhook_url_env": "str", "telegram_token_env": "str",
               "telegram_chat_id_env": "str", "telegram_api_base": "nestr", "timeout_seconds": "pos"},
}
ENUMS = {("general", "timeframe"): list(TIMEFRAMES), ("data", "source"): ["synthetic", "csv", "ccxt"],
         ("risk", "sizing_mode"): ["fraction", "atr"]}


def _num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and v == v and abs(v) != float("inf")


def _check(kind: str, v: Any, where: str, enum: Optional[List[str]]) -> Optional[str]:
    if kind == "bool":
        return None if isinstance(v, bool) else "%s must be true or false" % where
    if kind in ("str", "nestr", "enum"):
        if not isinstance(v, str):
            return "%s must be a string" % where
        if kind in ("nestr", "enum") and not v.strip():
            return "%s must not be empty" % where
        if kind == "enum" and enum and v not in enum:
            return "%s must be one of: %s (got %r)" % (where, ", ".join(enum), v)
        return None
    if kind == "list_str":
        if not isinstance(v, list) or not all(isinstance(x, str) and x for x in v):
            return "%s must be a list of non-empty strings" % where
        return None
    if kind == "table":
        return None if isinstance(v, dict) else "%s must be a table" % where
    if kind in ("int", "posint", "nonnegint"):
        if isinstance(v, bool) or not isinstance(v, int):
            return "%s must be an integer" % where
        if kind == "posint" and v < 1:
            return "%s must be >= 1" % where
        if kind == "nonnegint" and v < 0:
            return "%s must be >= 0" % where
        return None
    if not _num(v):
        return "%s must be a finite number" % where
    if kind == "pos" and not v > 0:
        return "%s must be > 0" % where
    if kind == "nonneg" and v < 0:
        return "%s must be >= 0" % where
    if kind == "frac" and not 0 < v <= 1:
        return "%s must be in (0, 1] (a fraction, e.g. 0.25 = 25%%)" % where
    if kind == "frac0" and not 0 <= v <= 1:
        return "%s must be in [0, 1] (a fraction; 0 disables)" % where
    return None


class Section:
    def __init__(self, data: Dict[str, Any]):
        self.__dict__["_d"] = data

    def __getattr__(self, name: str) -> Any:
        try:
            return self.__dict__["_d"][name]
        except KeyError:
            raise AttributeError(name)

    def to_dict(self) -> Dict[str, Any]:
        return dict(self._d)


class Config:
    def __init__(self, data: Dict[str, Dict[str, Any]]):
        self._data = data
        for name, sec in data.items():
            setattr(self, name, Section(sec))

    def as_dict(self) -> Dict[str, Any]:
        return json.loads(json.dumps(self._data))

    def risk_limits(self) -> RiskLimits:
        return RiskLimits(**self._data["risk"])


def validate(raw: Dict[str, Any]) -> Config:
    problems: List[str] = []
    out: Dict[str, Dict[str, Any]] = {}
    for sec in raw:
        if sec not in DEFAULTS:
            hint = difflib.get_close_matches(sec, list(DEFAULTS), n=1)
            problems.append("unknown section [%s]%s" % (sec, " (did you mean [%s]?)" % hint[0] if hint else ""))
    for sec, defaults in DEFAULTS.items():
        given = raw.get(sec, {})
        if not isinstance(given, dict):
            problems.append("[%s] must be a table" % sec)
            given = {}
        merged = json.loads(json.dumps(defaults))
        for k, v in given.items():
            if k not in defaults:
                hint = difflib.get_close_matches(k, list(defaults), n=1)
                problems.append("unknown key %s.%s%s" % (sec, k, " (did you mean %r?)" % hint[0] if hint else ""))
                continue
            merged[k] = v
            err = _check(RULES[sec][k], v, "%s.%s" % (sec, k), ENUMS.get((sec, k)))
            if err:
                problems.append(err)
        out[sec] = merged
    if not problems:
        _cross_checks(out, problems)
    if problems:
        raise ConfigError(problems)
    if not out["risk"]["allowed_symbols"]:
        out["risk"]["allowed_symbols"] = [out["general"]["symbol"]]
    return Config(out)


def _cross_checks(c: Dict[str, Dict[str, Any]], problems: List[str]) -> None:
    if c["data"]["source"] == "csv" and not c["data"]["csv_path"]:
        problems.append("data.csv_path is required when data.source = \"csv\"")
    if c["strategy"]["name"] not in available():
        problems.append("strategy.name %r unknown (available: %s)" % (c["strategy"]["name"], ", ".join(sorted(available()))))
    r = c["risk"]
    if r["max_drawdown"] and r["daily_loss_limit"] and r["daily_loss_limit"] > r["max_drawdown"]:
        problems.append("risk.daily_loss_limit must not exceed risk.max_drawdown")
    if r["max_order_notional"] < r["min_order_notional"]:
        problems.append("risk.max_order_notional must be >= risk.min_order_notional")
    if r["sizing_mode"] == "atr":
        for limit_key in ("daily_loss_limit", "max_drawdown"):
            if r[limit_key] and r["risk_per_trade"] > r[limit_key]:
                problems.append("risk.risk_per_trade must not exceed risk.%s (one stopped trade would trip it)" % limit_key)
    live = c["live"]
    if live["confirm_phrase"] and len(live["confirm_phrase"]) < 12:
        problems.append("live.confirm_phrase must be at least 12 characters (a deliberate sentence)")
    if c["general"]["symbol"] not in (r["allowed_symbols"] or [c["general"]["symbol"]]):
        problems.append("general.symbol %r is not in risk.allowed_symbols" % c["general"]["symbol"])


# ---------------------------------------------------------------- loading
_KEY_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_INT_RE = re.compile(r"^[+-]?\d+(_\d+)*$")
_FLOAT_RE = re.compile(r"^[+-]?(\d+(_\d+)*)(\.\d+)?([eE][+-]?\d+)?$")


def _strip_comment(line: str) -> str:
    quote = ""
    for i, ch in enumerate(line):
        if quote:
            if ch == "\\" and quote == '"':
                continue
            if ch == quote:
                quote = ""
        elif ch in "\"'":
            quote = ch
        elif ch == "#":
            return line[:i]
    return line


def _split_array(inner: str, where: str) -> List[str]:
    parts, cur, quote, depth = [], "", "", 0
    prev = ""
    for ch in inner:
        if quote:
            cur += ch
            if ch == quote and not (quote == '"' and prev == "\\"):
                quote = ""
        elif ch in "\"'":
            quote = ch
            cur += ch
        elif ch == "[":
            depth += 1
            cur += ch
        elif ch == "]":
            depth -= 1
            cur += ch
        elif ch == "," and depth == 0:
            parts.append(cur)
            cur = ""
        else:
            cur += ch
        prev = ch
    if cur.strip():
        parts.append(cur)
    return parts


def _parse_value(s: str, where: str) -> Any:
    s = s.strip()
    if not s:
        raise ConfigError(["%s: missing value" % where])
    if s[0] == '"':
        i = 1
        while i < len(s):
            if s[i] == "\\":
                i += 2
                continue
            if s[i] == '"':
                break
            i += 1
        else:
            raise ConfigError(["%s: unterminated string" % where])
        if i != len(s) - 1:
            raise ConfigError(["%s: unexpected characters after string" % where])
        try:
            return json.loads(s)
        except ValueError:
            raise ConfigError(["%s: bad escape in string" % where])
    if s[0] == "'":
        if len(s) < 2 or s[-1] != "'":
            raise ConfigError(["%s: unterminated string" % where])
        return s[1:-1]
    if s in ("true", "false"):
        return s == "true"
    if s[0] == "[":
        if s[-1] != "]":
            raise ConfigError(["%s: arrays must be on one line in the fallback TOML parser" % where])
        return [_parse_value(p, where) for p in _split_array(s[1:-1], where)]
    if s[0] == "{":
        raise ConfigError(["%s: inline tables are not supported (use a [section])" % where])
    if _INT_RE.match(s):
        return int(s.replace("_", ""))
    if _FLOAT_RE.match(s):
        return float(s.replace("_", ""))
    raise ConfigError(["%s: cannot parse value %r" % (where, s)])


def parse_toml_minimal(text: str) -> Dict[str, Any]:
    """Strict TOML subset: [tables], [a.b], key = string|int|float|bool|one-line array."""
    root: Dict[str, Any] = {}
    cur = root
    seen = set()
    for n, raw in enumerate(text.splitlines(), 1):
        line = _strip_comment(raw).strip()
        where = "line %d" % n
        if not line:
            continue
        if line.startswith("["):
            if line.startswith("[["):
                raise ConfigError(["%s: arrays of tables are not supported" % where])
            if not line.endswith("]"):
                raise ConfigError(["%s: malformed table header" % where])
            name = line[1:-1].strip()
            parts = [p.strip() for p in name.split(".")]
            if not all(_KEY_RE.match(p) for p in parts):
                raise ConfigError(["%s: bad table name %r" % (where, name)])
            if name in seen:
                raise ConfigError(["%s: table [%s] defined twice" % (where, name)])
            seen.add(name)
            cur = root
            for p in parts:
                nxt = cur.setdefault(p, {})
                if not isinstance(nxt, dict):
                    raise ConfigError(["%s: %s is not a table" % (where, p)])
                cur = nxt
            continue
        key, eq, val = line.partition("=")
        key = key.strip()
        if not eq or not _KEY_RE.match(key):
            raise ConfigError(["%s: expected `key = value` (dotted keys are not supported)" % where])
        if key in cur:
            raise ConfigError(["%s: duplicate key %r" % (where, key)])
        cur[key] = _parse_value(val, where)
    return root


def load_raw(path: str) -> Dict[str, Any]:
    if not os.path.isfile(path):
        raise ConfigError(["config file not found: %s" % path])
    with open(path, "rb") as fh:
        data = fh.read()
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ConfigError(["%s is not valid UTF-8" % path])
    try:
        if path.lower().endswith(".json"):
            return json.loads(text)
        if _tomllib is not None:
            return _tomllib.loads(text)
        return parse_toml_minimal(text)
    except ConfigError as exc:
        raise ConfigError(["%s: %s" % (path, p) for p in exc.problems])
    except Exception as exc:
        raise ConfigError(["%s: %s" % (path, exc)])


def set_path(raw: Dict[str, Any], dotted: str, value: Any) -> None:
    sec, _, key = dotted.partition(".")
    raw.setdefault(sec, {})
    if not isinstance(raw[sec], dict):
        raise ConfigError(["[%s] must be a table" % sec])
    raw[sec][key] = value


def load_config(path: Optional[str], overrides: Optional[Dict[str, Any]] = None) -> Config:
    raw = load_raw(path) if path else {}
    if not isinstance(raw, dict):
        raise ConfigError(["top level of the config must be a table/object"])
    for k, v in (overrides or {}).items():
        set_path(raw, k, v)
    return validate(raw)
