"""EXPERIMENTAL live adapter built on ccxt (spot, long-only).

STATUS: this adapter has NOT been tested against any real exchange, sandbox or
mainnet. It is unit-tested only against a fake ccxt object. Treat it as a
starting point for your own review, not as something to trust with money.

Safety properties implemented here:
  * ccxt is imported lazily and only when this adapter is used
  * SANDBOX/TESTNET unless every mainnet gate in ``check_gates`` is satisfied
  * API keys come ONLY from environment variables, are registered with the log
    redactor and are never written to state, logs or CLI output
  * every order that adds exposure is hard-capped by ``live.max_order_notional``
    (reduce-only orders are exempt so a position can always be closed)
  * orders carry a deterministic ``clientOrderId`` (idempotency across restarts)
  * the position is tracked from this bot's own fills, never from the whole
    account balance, so coins you hold for other reasons are not touched
"""
from __future__ import annotations

import os
from typing import Any, Callable, Dict, List, Mapping, Optional

from .. import logs
from ..broker import Broker, BrokerError
from ..models import Bar, Fill, Order, Position

ENV_PREFIX = "TRADINGBOT_"
# names of environment variables (not values)
ENV_KEY = ENV_PREFIX + "API_KEY"
ENV_SECRET = ENV_PREFIX + "API_SECRET"
ENV_PASSPHRASE = ENV_PREFIX + "API_PASSPHRASE"
ENV_ALLOW_MAINNET = ENV_PREFIX + "ALLOW_MAINNET"


class LiveGateError(Exception):
    def __init__(self, problems: List[str]):
        self.problems = problems
        super().__init__("; ".join(problems))


def check_gates(mainnet: bool, flag_understand: bool, live_cfg: Any, env: Mapping[str, str],
                input_fn: Optional[Callable[[str], str]], interactive: bool = True) -> None:
    """Raise LiveGateError listing EVERY unmet gate. Returns None only if all pass.

    Sandbox needs: live.enabled, API keys in the environment.
    Mainnet additionally needs: --live (that is what ``mainnet`` means),
    --i-understand-the-risks, TRADINGBOT_ALLOW_MAINNET=yes, a configured
    live.confirm_phrase typed exactly at an interactive prompt."""
    problems: List[str] = []
    if not live_cfg.enabled:
        problems.append("live.enabled is false in the config")
    if not env.get(ENV_KEY) or not env.get(ENV_SECRET):
        problems.append("%s and %s must be set in the environment (keys are never read from files or "
                        "CLI arguments)" % (ENV_KEY, ENV_SECRET))
    if mainnet:
        if not flag_understand:
            problems.append("--i-understand-the-risks is missing")
        if env.get(ENV_ALLOW_MAINNET) != "yes":
            problems.append("environment variable %s=yes is not set" % ENV_ALLOW_MAINNET)
        if not live_cfg.confirm_phrase:
            problems.append("live.confirm_phrase is not set in the config")
    if problems:
        raise LiveGateError(problems)
    if mainnet:
        if input_fn is None or not interactive:
            raise LiveGateError(["mainnet requires an interactive terminal for the confirmation phrase"])
        typed = input_fn("Type the confirmation phrase from live.confirm_phrase to trade REAL money: ")
        if typed != live_cfg.confirm_phrase:
            raise LiveGateError(["confirmation phrase did not match"])


def _load_ccxt(ccxt_module: Any) -> Any:
    if ccxt_module is not None:
        return ccxt_module
    try:
        import ccxt  # type: ignore
    except ImportError:
        raise BrokerError("ccxt is not installed (`pip install ccxt`); it is optional and only needed "
                          "for the experimental live adapter")
    return ccxt


class CcxtBroker(Broker):
    def __init__(self, exchange_id: str, symbol: str, env: Mapping[str, str], sandbox: bool = True,
                 max_order_notional: float = 25.0, ccxt_module: Any = None):
        if "/" not in symbol:
            raise BrokerError("symbol must look like BASE/QUOTE, got %r" % symbol)
        if not max_order_notional > 0:
            raise BrokerError("live.max_order_notional must be > 0")
        key, secret, pw = env.get(ENV_KEY), env.get(ENV_SECRET), env.get(ENV_PASSPHRASE)
        if not key or not secret:
            raise BrokerError("API credentials missing from the environment")
        logs.REDACTOR.add(key, secret, pw)
        ccxt = _load_ccxt(ccxt_module)
        cls = getattr(ccxt, exchange_id, None)
        if cls is None:
            raise BrokerError("ccxt has no exchange %r" % exchange_id)
        cfg: Dict[str, Any] = {"apiKey": key, "secret": secret, "enableRateLimit": True}
        if pw:
            cfg["password"] = pw
        self._ex = cls(cfg)
        self.sandbox = sandbox
        if sandbox:
            try:
                self._ex.set_sandbox_mode(True)
            except Exception as exc:
                raise BrokerError("exchange %r offers no sandbox/testnet (%s); refusing to continue"
                                  % (exchange_id, type(exc).__name__))
        self._ex.load_markets()
        self.exchange_id = exchange_id
        self.symbol = symbol
        self.base, self.quote = symbol.split("/", 1)
        self.max_order_notional = float(max_order_notional)
        self._cash = 0.0
        self._pos = Position()
        self._seen: List[str] = []
        self.fees_paid = 0.0
        self.last_prices: Dict[str, float] = {}
        self.duplicates_ignored = 0
        self._refresh_cash()

    def __repr__(self) -> str:
        return "<CcxtBroker %s %s sandbox=%s keys=masked>" % (self.exchange_id, self.symbol, self.sandbox)

    # ---- state ------------------------------------------------------
    def _refresh_cash(self) -> None:
        bal = self._ex.fetch_balance()
        free = (bal.get(self.quote) or {}).get("free")
        if free is None:
            free = (bal.get("free") or {}).get(self.quote, 0.0)
        self._cash = float(free or 0.0)
        held = (bal.get(self.base) or {}).get("total")
        if held is not None and float(held) + 1e-9 < self._pos.qty:
            logs.get_logger().warning(
                "exchange balance of %s (%.8f) is below the bot's tracked position (%.8f)"
                % (self.base, float(held), self._pos.qty), extra={"event": "position_mismatch", "data": {}})

    @property
    def cash(self) -> float:
        return self._cash

    def position(self, symbol: str) -> Position:
        return Position(self._pos.qty, self._pos.avg_price) if symbol == self.symbol else Position()

    def positions(self) -> Dict[str, Position]:
        return {self.symbol: self.position(self.symbol)} if self._pos.qty else {}

    def equity(self, prices: Optional[Dict[str, float]] = None) -> float:
        px = dict(self.last_prices)
        if prices:
            px.update(prices)
        return self._cash + self._pos.qty * px.get(self.symbol, self._pos.avg_price)

    def pending_count(self, symbol: str) -> int:
        return 0  # market orders only; they complete within submit()

    def has_order(self, order_id: str) -> bool:
        return order_id in self._seen

    def has_order_prefix(self, prefix: str) -> bool:
        return any(s.startswith(prefix) for s in self._seen)

    def advance(self, symbol: str, bar: Bar) -> List[Fill]:
        self.last_prices[symbol] = bar.close
        self._refresh_cash()
        return []

    # ---- orders -----------------------------------------------------
    def submit(self, order: Order) -> Optional[Fill]:
        if order.id in self._seen:
            self.duplicates_ignored += 1
            return None
        if order.symbol != self.symbol or order.side not in ("buy", "sell") or order.type != "market":
            raise BrokerError("live adapter supports market orders for %s only" % self.symbol)
        if not order.qty > 0:
            raise BrokerError("order qty must be > 0")
        if order.side == "sell" and order.qty > self._pos.qty + 1e-9:
            raise BrokerError("spot adapter cannot sell more than the tracked position (no shorting)")
        ticker = self._ex.fetch_ticker(self.symbol)
        ref = float(ticker.get("last") or ticker.get("close") or 0.0)
        if ref <= 0:
            raise BrokerError("no valid reference price from exchange")
        if not order.reduce_only and order.qty * ref > self.max_order_notional * (1 + 1e-9):
            raise BrokerError("order notional %.2f exceeds live.max_order_notional %.2f; refused"
                              % (order.qty * ref, self.max_order_notional))
        amount = order.qty
        if hasattr(self._ex, "amount_to_precision"):
            amount = float(self._ex.amount_to_precision(self.symbol, amount))
        if amount <= 0:
            raise BrokerError("order amount rounds to zero for this market")
        self._seen.append(order.id)
        resp = self._ex.create_order(self.symbol, "market", order.side, amount, None,
                                     {"clientOrderId": order.id})
        filled = float(resp.get("filled") or 0.0)
        if filled <= 0:
            return Fill(order.id, order.symbol, order.side, amount, 0.0, 0.0, order.ts, "rejected",
                        "exchange reported nothing filled (status=%s)" % resp.get("status"))
        price = float(resp.get("average") or resp.get("price") or ref)
        fee_info = resp.get("fee") or {}
        fee = float(fee_info.get("cost") or 0.0)
        net_qty = filled
        if fee_info.get("currency") == self.base:
            if order.side == "buy":
                net_qty = filled - fee
            fee *= price
        return self._book(order, net_qty, price, fee)

    def _book(self, order: Order, qty: float, price: float, fee: float) -> Fill:
        realized = 0.0
        p = self._pos
        if order.side == "buy":
            total = p.qty + qty
            p.avg_price = (p.qty * p.avg_price + qty * price) / total if total > 0 else price
            p.qty = total
        else:
            realized = min(qty, p.qty) * (price - p.avg_price)
            p.qty = max(0.0, p.qty - qty)
            if p.qty < 1e-12:
                p.qty, p.avg_price = 0.0, 0.0
        self.fees_paid += fee
        self.last_prices[order.symbol] = price
        self._refresh_cash()
        return Fill(order.id, order.symbol, order.side, qty, price, fee, order.ts, "filled", order.reason, realized)

    # ---- persistence (never contains credentials) --------------------
    def to_dict(self) -> Dict[str, Any]:
        return {"initial_cash": self._cash, "cash": self._cash,
                "positions": {self.symbol: self._pos.to_dict()} if self._pos.qty else {},
                "pending": [], "seen_ids": self._seen[-5000:], "fees_paid": self.fees_paid,
                "realized": 0.0, "fill_count": 0, "duplicates_ignored": self.duplicates_ignored,
                "last_prices": dict(self.last_prices)}

    def load_dict(self, d: Dict[str, Any]) -> None:
        pos = (d.get("positions") or {}).get(self.symbol)
        self._pos = Position(**pos) if pos else Position()
        self._seen = list(d.get("seen_ids", []))
        self.fees_paid = float(d.get("fees_paid", 0.0))
        self.last_prices = {k: float(v) for k, v in d.get("last_prices", {}).items()}
