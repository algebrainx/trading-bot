"""Wiring: build feeds / brokers / engines from a validated Config."""
from __future__ import annotations

from typing import Any, Mapping, Optional

from . import logs
from .broker import PaperBroker
from .config import Config
from .engine import Engine
from .feeds import CcxtFeed, CsvReplayFeed, DataFeed, SyntheticFeed
from .notify import Notifier
from .risk import RiskManager
from .state import StateStore
from .strategies import create


def build_feed(cfg: Config, delay: float = 0.0, sandbox: bool = True, ccxt_module: Any = None) -> DataFeed:
    g, d = cfg.general, cfg.data
    if d.source == "csv":
        return CsvReplayFeed(d.csv_path, g.symbol, g.timeframe, delay)
    if d.source == "ccxt":
        return CcxtFeed(d.exchange, g.symbol, g.timeframe, sandbox=sandbox, poll_seconds=d.poll_seconds,
                        ccxt_module=ccxt_module)
    return SyntheticFeed(g.symbol, g.timeframe, d.seed, d.bars, d.start_price, delay)


def build_paper_broker(cfg: Config) -> PaperBroker:
    p = cfg.paper
    return PaperBroker(p.initial_cash, p.fee_bps, p.slippage_bps, cfg.risk.allow_short, p.limit_ttl_bars)


def build_engine(cfg: Config, mode: str, feed: DataFeed, broker: Any, state_path: Optional[str],
                 close_at_end: bool = False, record: bool = True,
                 env: Optional[Mapping[str, str]] = None, limits: Any = None,
                 durable: bool = True) -> Engine:
    strategy = create(cfg.strategy.name, cfg.strategy.params)
    risk = RiskManager(limits or cfg.risk_limits())
    notifier = Notifier.from_config(cfg.notify, env)
    return Engine(cfg.general.symbol, feed, strategy, broker, risk, StateStore(state_path, durable), mode=mode,
                  history_limit=cfg.general.history_limit, heartbeat_bars=cfg.general.heartbeat_bars,
                  close_at_end=close_at_end, record=record, notifier=notifier,
                  notify_fills=cfg.notify.on_fills)
