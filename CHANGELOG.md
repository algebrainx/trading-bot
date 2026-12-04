# Changelog

All notable changes to this project are documented here. Format based on
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

## [0.2.0] - 2026-12-04

### Added
- `python -m tradingbot sweep --strategy X --grid "fast=5:20:5,slow=20:60:10"`: backtests a strategy over a parameter
  grid with a hard cap of 200 combinations, a chronological in-sample / out-of-sample split (`--split`), a table
  sorted by out-of-sample Sharpe with an explicit overfitting warning, and `--json` output. Invalid combinations are
  skipped and reported.
- `python -m tradingbot backtest --report report.html`: a single self-contained HTML report with inline SVG equity
  (with buy & hold) and drawdown charts, metrics, trade table, configuration, seed, a SYNTHETIC/CSV data badge and
  a disclaimer. No scripts or external requests; all values are HTML-escaped.
- Loss-streak / stop-out cooldown guard: `risk.loss_streak_limit`, `risk.cooldown_on_stop_out`,
  `risk.cooldown_bars` (flags `--loss-streak-limit`, `--cooldown-bars`, `--cooldown-on-stop-out`). Blocks new
  exposure (veto rule `cooldown`) for M bars, never blocks exits, persisted in the state file (older state files
  still load) and shown by `status`.
- Optional ATR-based position sizing (`risk.sizing_mode = "atr"`, `risk_per_trade`, `atr_period`, `atr_stop_mult`) and
  trailing stop (`risk.trailing_stop`, `risk.trailing_atr_mult`) in the RiskManager, with an `atr()` indicator,
  an ATR stop exit, validation (`risk_per_trade` may not exceed the daily-loss / drawdown limits), config example
  entries and CLI flags `--sizing-mode`, `--risk-per-trade`, `--trailing-stop`. Every existing limit still vetoes.
  The trailing high-water mark and entry ATR are persisted in the state file (older state files still load).
- Strategies `bollinger_meanrev` (buy below the lower Bollinger Band, exit at the middle band) and
  `macd_momentum` (long while MACD is above its signal line), with pure-python `bollinger()` and `macd()`
  indicators tested against hand-computed values. Parameters are validated; documented in the README.

### Changed
- CI: run on `ubuntu-24.04` instead of `ubuntu-latest` (which moved to a release without Python 3.9) and
  stop cancelling the other matrix jobs when one fails.

## [0.1.0]

- Initial release: paper-first trading framework with risk manager, kill switch, paper broker, four
  example strategies, backtests, resumable paper trading and an experimental, gated live adapter.
