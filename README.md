# trading-bot

**A safety-first algorithmic trading bot framework: paper trading by default, risk management before strategy, a kill switch that halts the bot until you reset it.**
Pure Python standard library for the core (3.9+), no dependencies, fully tested, runs offline.

*Deutsch: [README.de.md](README.de.md)*

> [!CAUTION]
> **Trading can lose all of your money. This is educational software, not financial advice.**
> - **Paper trading is the default. Live trading is off** and needs several deliberate steps ([Live mode](#live-mode-experimental)).
> - The exchange adapter is **experimental and has NOT been tested against any real exchange**. It has only been unit-tested against a fake `ccxt` object.
> - **No result in this repository is a performance claim.** All numbers in this README come from random *synthetic* data. Backtests, even good-looking ones, say very little about the future ([why](#faq-why-does-my-backtest-look-better-than-live)).
> - The risk manager limits damage; it cannot prevent loss. Bugs, bad data, outages, gaps and your own settings can all lose money.
> - You alone are responsible for what you run. See [DISCLAIMER.md](DISCLAIMER.md). Provided "as is" under the [MIT license](LICENSE).

```text
$ python -m tradingbot backtest
WARNING DATA IS SYNTHETIC (random numbers, not a market). Results mean nothing about real trading.
CRITICAL KILL SWITCH: drawdown 15.45% >= max_drawdown 15.00%
== Run summary (SYNTHETIC data - not a real market) ==
  strategy                   sma_cross {"fast": 10, "short": false, "slow": 30}
  status                     halted
  bars                       969
  final equity               8602.13
  total return               -13.98 %
  max drawdown               15.48 %
  fills / closing fills      101 / 28
  fees paid                  123.87
  kill switch                TRIPPED: drawdown 15.45% >= max_drawdown 15.00%
```

That run is real output and it is the point: on random data a trend strategy has no edge, pays fees on every whipsaw, and the bot stops itself at the loss limit you configured instead of hoping.

## Contents

[Architecture](#architecture) | [Quickstart](#quickstart-backtest-in-60-seconds) | [Safety model](#safety-model) | [Commands](#commands) | [Write a strategy](#how-to-write-a-strategy) | [Configuration](#configuration-reference) | [Live mode](#live-mode-experimental) | [Docker](#docker) | [FAQ](#faq-why-does-my-backtest-look-better-than-live) | [Limitations](#limitations) | [Tests](#tests)

## Architecture

```text
  DataFeed                 Strategy               RiskManager                Broker
  --------                 --------               -----------                ------
  CsvReplayFeed   bar      on_bar(ctx)  Signal    veto / resize     Order    PaperBroker (default)
  SyntheticFeed  ------>   sma_cross    ------>   * kill switch     ------>  CcxtBroker (EXPERIMENTAL,
  CcxtFeed(opt.)           rsi_reversion  target   * daily loss               sandbox unless 4 gates)
  closed bars only         donchian_...   in       * stop / take-profit          |
        ^                  grid_dca       [-1, 1]  * position + order caps       | fills at the NEXT
        |                  your own                * rate limits, cash buffer    | bar's open
        |                                          * symbol allow-list           v
        |                                                                  Fill (fee, slippage)
        |                                                                       |
        +--------------------------- Engine loop <------------------------------+
                                   state.json (atomic)  |  logs/*.jsonl  |  notify (opt.)
```

The strategy only expresses an opinion (a target position between -1 and +1). It never touches a broker. The `RiskManager` decides what, if anything, becomes an order. The same `Engine` runs backtests and paper trading; a backtest is paper trading without delays and without a state file, so what you test is the code path you run.

| Module | Role |
|---|---|
| `feeds.py` | `CsvReplayFeed`, `SyntheticFeed` (seeded, labelled SYNTHETIC), optional `CcxtFeed` (public data only, lazy import) |
| `strategies.py`, `indicators.py` | Strategy interface, registry, 6 built-ins, pure-python indicators (SMA/EMA, RSI, Bollinger, MACD, ...) |
| `risk.py` | The risk manager. The core of the project |
| `broker.py` | `Broker` interface, `PaperBroker` (fees, slippage, next-open fills, atomic JSON state) |
| `brokers/ccxt_broker.py` | **Experimental** live adapter and the live gates |
| `engine.py` | Loop, graceful shutdown, heartbeat, idempotent order ids, metrics, CSV output |
| `sweep.py` | Parameter grid sweep with in-sample / out-of-sample split and a hard grid-size cap |
| `report.py` | Self-contained HTML backtest report (inline SVG, no scripts, no network) |
| `notify.py` | Optional webhook / Telegram notifications (urllib) |
| `config.py` | TOML / JSON config with strict validation |

## Quickstart: backtest in 60 seconds

Requires Python 3.9 or newer. No installation, no dependencies.

```bash
git clone https://github.com/algebrainx/trading-bot.git
cd trading-bot
python -m tradingbot backtest
```

That generates seeded synthetic data (deterministic: same seed, same result), runs `sma_cross` through the full risk pipeline and writes `backtest-out/trades.csv`, `equity.csv` and `summary.json`. Try other strategies, seeds and limits:

```bash
python -m tradingbot strategies
python -m tradingbot backtest --strategy rsi_reversion --seed 7 --bars 3000
python -m tradingbot backtest --strategy donchian_breakout --param entry=30 --max-position 0.1
python -m tradingbot backtest --config config.example.toml --stop-loss 0.03
```

Write a single self-contained HTML report (equity and drawdown curves as inline SVG, metrics, trade table, configuration, seed, data label and disclaimer):

```bash
python -m tradingbot backtest --report report.html
```

The file has inline CSS and SVG only: no scripts, fonts, images or other requests, so it can be opened offline or attached to an e-mail. Everything that comes from data, config or strategy text is HTML-escaped. A prominent badge says `SYNTHETIC DATA` or `CSV DATA`. The trade table shows the first 500 fills (all of them are in `trades.csv`) and the configuration section omits `live` and `notify`.

Use your own data (CSV with a `timestamp` column in epoch seconds/ms or ISO-8601, plus `open,high,low,close[,volume]`):

```bash
python -m tradingbot sample-data --bars 500 --out sample.csv     # example file, SYNTHETIC
python -m tradingbot backtest --csv sample.csv --timeframe 1h
```

Paper trading with persistent, resumable state (replays the data bar by bar as if it were live):

```bash
python -m tradingbot paper --max-bars 200 --quiet     # stops after 200 bars
python -m tradingbot status                           # inspect cash, positions, kill switch
python -m tradingbot paper --quiet                    # resumes where it stopped, no duplicate orders
```

```text
$ python -m tradingbot status
tradingbot status  (state/paper-state.json)
  symbol                 SYNTH/USD
  mode                   paper
  data                   SYNTHETIC(seed=42)
  bars_processed         200
  cash                   7422.33
  equity                 9989.19
  positions              {"SYNTH/USD": {"avg_price": 103.49, "qty": 24.14}}
  pending_orders         0
  fees_paid              22.46
  kill_switch            {"reason": "", "tripped": false}
  ...
```

ATR sizing and a trailing stop (a synthetic-data run, for illustration only):

```bash
python -m tradingbot backtest --sizing-mode atr --risk-per-trade 0.005 --trailing-stop 0.04
```

With `--sizing-mode atr` the strategy's signal still only says *whether* and how convincingly to be long; the risk manager sizes the position from volatility (calmer market: larger position, wilder market: smaller). `risk_per_trade` must not exceed `daily_loss_limit` or `max_drawdown`, since one stopped trade would otherwise trip them. A stop is only a bar-close check: gaps can lose more than `risk_per_trade`.

Pausing after losses (entries only; exits are never blocked):

```bash
python -m tradingbot backtest --loss-streak-limit 3 --cooldown-on-stop-out --cooldown-bars 24
```

The pause counts bars of strategy decisions: with `cooldown_bars = 24` the 24 bars after the losing fill (or the stop-out) cannot add exposure, the 25th can. `status` shows the remaining bars. Closing fills are counted individually, so a strategy that scales out in steps (`grid_dca`) can produce several losses from one position.

Seeing the kill switch work (a tight 5 % limit on the same data):

```text
$ python -m tradingbot paper --max-drawdown 0.05 --daily-loss-limit 0.04 --state state/k.json --quiet
CRITICAL KILL SWITCH: drawdown 5.09% >= max_drawdown 5.00%
  status                     halted
  kill switch                TRIPPED: drawdown 5.09% >= max_drawdown 5.00%
HALTED by the kill switch. Review the situation, then: python -m tradingbot reset-killswitch --state state/k.json
$ echo $?
3
$ python -m tradingbot paper --state state/k.json     # restart: still halted, places no orders
$ python -m tradingbot reset-killswitch --state state/k.json
Kill switch reason: drawdown 5.09% >= max_drawdown 5.00%
Type RESET to re-enable trading after you reviewed the situation:
```

## Safety model

Every order passes the risk manager. Checks run in this order and the first match wins:

| Guard | What it does | Config key (default) |
|---|---|---|
| **Paper by default** | The `backtest` and `paper` commands only simulate. Nothing in them can reach an exchange | n/a |
| **Max-drawdown kill switch** | Drawdown from peak equity at or above the limit: flatten, then halt until you run `reset-killswitch`. Persisted in the state file, survives restarts. Recovery of the price does not re-enable it | `risk.max_drawdown` (0.15) |
| **Daily loss limit** | Loss versus the start of the UTC day at or above the limit: flatten and pause entries until the next UTC day | `risk.daily_loss_limit` (0.03) |
| **Stop-loss / take-profit** | Per position versus average entry, evaluated on each bar close; closes the position | `risk.stop_loss` (0.05), `risk.take_profit` (0.10) |
| **Trailing stop** (optional) | Closes a position that fell this fraction (`trailing_stop`) or this many ATRs (`trailing_atr_mult`) from its best close since entry. The best close is persisted, so a restart does not loosen the stop. Off by default | `risk.trailing_stop` (0), `risk.trailing_atr_mult` (0) |
| **Loss-streak / stop-out cooldown** (optional) | After `loss_streak_limit` consecutive losing closing fills, or (with `cooldown_on_stop_out`) after a stop-loss, ATR stop or trailing-stop exit, no NEW exposure for `cooldown_bars` bars (veto rule `cooldown`, with the reason and bars left in the log). Exits and size reductions are never blocked. A win resets the streak; after a pause a fresh streak must build up. Counters and the pause are persisted, so a restart cannot skip it. Off by default | `risk.loss_streak_limit` (0), `risk.cooldown_on_stop_out` (false), `risk.cooldown_bars` (24) |
| **Max position size** | Position value never targeted above this fraction of equity, however confident the strategy is | `risk.max_position_fraction` (0.25) |
| **ATR position sizing** (optional) | `sizing_mode = "atr"`: size = `risk_per_trade` x equity / (`atr_stop_mult` x ATR), so a move of `atr_stop_mult` ATRs against the entry loses about `risk_per_trade` of equity. The size is still capped by `max_position_fraction`, and every later guard (order cap, cash buffer, rate limits, allow-list, kill switch) still applies. An ATR stop at the same distance (ATR measured when the position was first seen) is enforced as an exit. Entries are vetoed (`atr_unavailable`) until `atr_period + 1` bars exist | `risk.sizing_mode` ("fraction"), `risk.risk_per_trade` (0.01), `risk.atr_period` (14), `risk.atr_stop_mult` (2.0) |
| **Max order notional** | Hard cap on any order that adds exposure; larger orders are resized and logged | `risk.max_order_notional` (1000) |
| **Order rate limits** | At most N new-exposure orders per 60 s and per UTC day (measured in bar time) | `risk.max_orders_per_minute` (5), `risk.max_orders_per_day` (50) |
| **Minimum cash buffer** | Buys are resized or vetoed so cash stays above this fraction of equity | `risk.min_cash_buffer` (0.10) |
| **Symbol allow-list** | Orders for other symbols are vetoed. An empty list vetoes everything | `risk.allowed_symbols` |
| **No shorting** | Short signals are clamped to flat unless explicitly enabled | `risk.allow_short` (false) |
| **Rebalance band** | Ignores size changes under a share of the max position, so price drift does not cause constant churn | `risk.rebalance_band` (0.15) |
| **One order in flight** | A new entry is vetoed while a previous order is unfilled | built in |
| **No lookahead** | An order created on the close of bar *t* fills at the open of bar *t+1*, never earlier, even after a restart | built in |
| **Idempotent order ids** | Ids derive from symbol and bar time. A replayed bar cannot create a second order; duplicate ids are ignored by the broker | built in |
| **Atomic, fsynced state** | State is written to a temp file and renamed. A corrupt state file stops the bot instead of being overwritten | built in |
| **Secrets** | Keys only from environment variables, redacted from every log line and console output, never written to state | see [SECURITY.md](SECURITY.md) |
| **Live gates** | Sandbox only unless four separate gates are passed; hard per-order cap inside the adapter | [Live mode](#live-mode-experimental) |

Exits (kill switch, daily limit, stop-loss, take-profit, and a strategy signal that closes a position) are never blocked by rate limits, caps or the allow-list: the bot must always be able to get out. Every veto is logged with its reason (`RISK VETO [rule] detail`) and counted in the run summary.

## Commands

```text
python -m tradingbot backtest   [--config F] [--strategy S] [--param K=V] [--csv F | --seed N --bars N]
                                [--cash N --fee-bps N --slippage-bps N] [risk overrides] [--out DIR] [--report FILE.html] [--verbose]
python -m tradingbot sweep      --grid "fast=5:20:5,slow=20:60:10" [--split 0.7] [--top N] [--json] + backtest options
python -m tradingbot paper      same options + [--state F] [--delay SECONDS] [--max-bars N]
python -m tradingbot status     [--state F] [--json]
python -m tradingbot reset-killswitch [--state F] [--yes]
python -m tradingbot strategies
python -m tradingbot sample-data [--out F] [--bars N] [--seed N] [--timeframe 1h]
python -m tradingbot live       EXPERIMENTAL, see below
```

Risk overrides: `--max-position`, `--max-order-notional`, `--stop-loss`, `--take-profit`, `--daily-loss-limit`, `--max-drawdown`, `--allow-short`, `--sizing-mode {fraction,atr}`, `--risk-per-trade`, `--trailing-stop`, `--loss-streak-limit`, `--cooldown-bars`, `--cooldown-on-stop-out`. Command-line values win over the config file. Exit codes: `0` ok, `1` error, `2` refused (live gates, declined confirmation), `3` halted by the kill switch.

`Ctrl+C` (SIGINT) and SIGTERM finish the current bar, save state and exit cleanly. A heartbeat is logged every `general.heartbeat_bars` bars and written to the state file. Logs go to the console and to `logs/tradingbot.jsonl` (one JSON object per line).

```text
$ python -m tradingbot strategies
bollinger_meanrev  Buy when the close falls below the lower Bollinger Band; exit when it returns to the middle band.
                   params: {"period": 20, "k": 2.0}
donchian_breakout  Long on a close above the prior N-bar high; flat on a close below the prior M-bar low.
                   params: {"entry": 20, "exit": 10}
grid_dca           EXAMPLE ONLY: scale in on dips, scale out on rallies in fixed steps. ...
                   params: {"grid_pct": 0.03, "step": 0.2}
macd_momentum      Long while the MACD line is above its signal line (positive histogram), otherwise flat.
                   params: {"fast": 12, "slow": 26, "signal": 9}
rsi_reversion      Buy when RSI is oversold, exit when it recovers above the exit level.
                   params: {"period": 14, "buy_below": 30.0, "exit_above": 55.0}
sma_cross          Long while the fast SMA is above the slow SMA, otherwise flat (or short if short=true).
                   params: {"fast": 10, "slow": 30, "short": false}
```

| Strategy | Idea | Parameters (default) | Constraints |
|---|---|---|---|
| `sma_cross` | Long while fast SMA > slow SMA, else flat (or short) | `fast` (10), `slow` (30), `short` (false) | `1 <= fast < slow` |
| `rsi_reversion` | Buy oversold, exit on recovery | `period` (14), `buy_below` (30), `exit_above` (55) | `period >= 2`, `0 < buy_below < exit_above < 100` |
| `donchian_breakout` | Long on a close above the prior N-bar high | `entry` (20), `exit` (10) | both `>= 2` |
| `bollinger_meanrev` | Buy a close below the lower Bollinger Band (SMA - k*sd), flat at or above the middle band (SMA) | `period` (20), `k` (2.0) | `period >= 2`, `0 < k <= 10` |
| `macd_momentum` | Long while MACD line (EMA fast - EMA slow) is above its signal line (EMA of MACD), else flat | `fast` (12), `slow` (26), `signal` (9) | `1 <= fast < slow`, `signal >= 1` |
| `grid_dca` | Scale in on dips, out on rallies (example only) | `grid_pct` (0.03), `step` (0.2) | `0 < grid_pct < 1`, `0 < step <= 1` |

Bollinger Bands use the population standard deviation. MACD starts after `slow + signal - 1` bars and only looks at the most recent `5 * (slow + signal)` closes, so the value does not depend on how much history is kept. Both strategies read closed bars only and derive their state from the indicator values and the position, so a restart behaves identically.

The built-in strategies are textbook examples to exercise the framework. They are not recommendations and have no demonstrated edge. `grid_dca` averages down and can lose a lot in a falling market.

### Parameter sweep

```bash
python -m tradingbot sweep --strategy sma_cross --grid "fast=5:20:5,slow=20:60:10"
python -m tradingbot sweep --strategy bollinger_meanrev --grid "period=10:30:10,k=1.5|2|2.5" --json
```

`--grid` takes `name=start:stop:step` (stop included) or `name=a|b|c` (also `true|false`), separated by commas. Parameters not in the grid come from `--param` or the defaults. Combinations a strategy rejects (for example `fast >= slow`) are skipped and counted.

- **Hard cap:** at most 200 combinations, checked before anything runs; it cannot be raised from the command line. The more combinations you try, the more the best one is just luck.
- **In-sample / out-of-sample:** the data is split in time (`--split`, default 0.7). Each combination is backtested on both parts. The out-of-sample run uses the in-sample bars only as indicator warm-up history and trades nothing there, so it never sees future data. Each part needs at least 30 bars.
- **Ranking:** the table is sorted by **out-of-sample** Sharpe (missing values last), not by the in-sample numbers. It also states at which out-of-sample rank the best in-sample combination landed, a quick overfitting check.
- **Warning:** every output ends with an explicit overfitting warning (selection bias, prefer plateaus over peaks, confirm on untouched data). `--json` prints the full result, including that warning, the split boundaries and the skipped combinations, and nothing else.
- Works on synthetic and CSV data (not `ccxt`). A sweep result on synthetic data means nothing about real markets.

### Paper broker model

Market orders fill at the **next bar's open** worse by `slippage_bps`; the fee is `fee_bps` of notional. Limit orders fill at the limit (or the open if better) when the next bar's range touches it, and expire after `limit_ttl_bars`. Orders that cannot be afforded, or that would short while shorting is disabled, are **rejected**, never silently altered. There are no partial fills, market impact, margin, borrow costs or funding. Accounting is checked by tests: `cash + positions value == equity`, and the sum of trade PnL (net of fees) equals the change in equity.

## How to write a strategy

A strategy receives a `StrategyContext` after each *closed* bar and returns a `Signal`: a target position in `[-1, 1]` (as a fraction of the risk manager's maximum position) or `HOLD`.

```python
# my_strategy.py
from tradingbot import indicators as ind
from tradingbot.models import Signal
from tradingbot.strategies import Strategy, register


@register
class MeanBand(Strategy):
    name = "mean_band"
    description = "Buy below the lower band, exit at the mean."
    DEFAULT_PARAMS = {"period": 20, "k": 2.0}        # unknown params are rejected

    def on_bar(self, ctx):                           # ctx.closes / highs / lows / price / position_qty ...
        mean = ind.sma(ctx.closes, self.params["period"])
        sd = ind.stdev(ctx.closes, self.params["period"])
        if mean is None or not sd:
            return Signal.hold("warming up")
        if ctx.price < mean - self.params["k"] * sd:
            return Signal.buy("price %.2f below lower band" % ctx.price)
        if ctx.price > mean:
            return Signal.flat("back at the mean")
        return Signal.hold()
```

```python
# run.py
import sys
import my_strategy                                    # importing registers "mean_band"
from tradingbot.cli import main
sys.exit(main(["backtest", "--strategy", "mean_band", "--param", "k=2.5", "--quiet"]))
```

Helpers: `Signal.buy()` (+1), `Signal.flat()` (0), `Signal.sell()` (-1, clamped to flat unless shorting is enabled), `Signal.hold()`, or `Signal(0.5, "half size")`. Rules that keep you honest: use only `ctx` (the bar that just closed and earlier ones), keep state out of the strategy where you can (derive it from `ctx.position_qty` / `ctx.avg_entry`, so a restart behaves the same), and never size positions yourself: the risk manager does that.

## Configuration reference

All keys are optional; see [config.example.toml](config.example.toml). TOML is read with `tomllib` (Python 3.11+) or a small strict built-in parser on 3.9/3.10; `.json` files also work. Unknown keys, wrong types and out-of-range values are errors that name the key (with a "did you mean" hint). Fractions are decimals (`0.05` = 5 %).

| Section | Key (default) | Meaning |
|---|---|---|
| `general` | `symbol` ("SYNTH/USD"), `timeframe` ("1h"), `state_path`, `log_dir`, `history_limit` (2000), `heartbeat_bars` (24) | What to trade and where state/logs live |
| `data` | `source` (synthetic / csv / ccxt), `seed`, `bars`, `start_price`, `csv_path`, `exchange`, `poll_seconds` | Data feed |
| `strategy` | `name`, `[strategy.params]` | Strategy and its parameters |
| `paper` | `initial_cash` (10000), `fee_bps` (10), `slippage_bps` (5), `limit_ttl_bars` (5) | Simulator costs |
| `risk` | see the safety model table, plus `min_order_notional` (10), `allow_short`, `allowed_symbols`, and the optional `sizing_mode`, `risk_per_trade`, `atr_period`, `atr_stop_mult`, `trailing_stop`, `trailing_atr_mult`, `loss_streak_limit`, `cooldown_on_stop_out`, `cooldown_bars` | Limits |
| `live` | `enabled` (false), `exchange`, `max_order_notional` (25), `confirm_phrase`, `state_path` | Experimental live mode |
| `notify` | `enabled` (false), `on_fills`, `webhook_url_env`, `telegram_token_env`, `telegram_chat_id_env`, `telegram_api_base`, `timeout_seconds` | Optional notifications |

There are deliberately **no API-key settings**: credentials cannot be put into a config file or onto the command line.

Notifications are off by default. When enabled, the webhook URL / Telegram token come from the environment variables named in the config (defaults `TRADINGBOT_WEBHOOK_URL`, `TRADINGBOT_TELEGRAM_TOKEN`, `TRADINGBOT_TELEGRAM_CHAT_ID`). They announce start/stop, kill switch, daily-loss pause and (optionally) fills. A failing endpoint never affects trading.

## Live mode (EXPERIMENTAL)

> [!WARNING]
> **The live adapter has NOT been tested against any real exchange, sandbox or mainnet.** It is unit-tested only against a fake `ccxt` object. It trades spot, long-only, market orders. Treat it as code to review and extend, not as something to trust with money. Using it is entirely at your own risk.

Needs `pip install ccxt` (optional; imported only when used). The `live` command always prints a warning banner.

**Sandbox / testnet (default).** Requires `live.enabled = true` in the config and credentials in the environment:

```bash
export TRADINGBOT_API_KEY=...        # from your exchange's TESTNET
export TRADINGBOT_API_SECRET=...
python -m tradingbot live --config my-config.toml
```

**Mainnet (real money)** requires **all** of these, otherwise the bot refuses to start and says which are missing:

| Gate | |
|---|---|
| 1 | `--live` on the command line |
| 2 | `--i-understand-the-risks` on the command line |
| 3 | environment variable `TRADINGBOT_ALLOW_MAINNET=yes` |
| 4 | `live.confirm_phrase` set in the config (at least 12 characters) **and typed exactly** at an interactive prompt (no terminal, no mainnet) |

Plus `live.enabled = true`, and keys in the environment (`TRADINGBOT_API_KEY`, `TRADINGBOT_API_SECRET`, optional `TRADINGBOT_API_PASSPHRASE`). Keys are never read from files or arguments, never written to logs or state, and masked in output. Every order that adds exposure is hard-capped by `live.max_order_notional` inside the adapter (default 25), independently of the risk manager. Orders carry a deterministic `clientOrderId`. The position is tracked from the bot's own fills, not from your whole account balance, so unrelated holdings are not touched. Known gaps: no limit orders, no order-status polling or reconciliation after a crash, no handling of partial fills or exchange-specific quirks, fees in a currency other than the quote/base asset are not converted.

```text
$ python -m tradingbot live
============================== LIVE TRADING WARNING ==============================
 This adapter is EXPERIMENTAL and has NOT been tested against a real exchange.
 ...
 Mode: sandbox/testnet
==================================================================================
REFUSING TO START live trading:
  - live.enabled is false in the config
  - TRADINGBOT_API_KEY and TRADINGBOT_API_SECRET must be set in the environment (...)
```

## Docker

```bash
docker build -t trading-bot .
docker run --rm -v tradingbot-data:/data trading-bot backtest
docker run --rm -v tradingbot-data:/data trading-bot paper --max-bars 200 --quiet
docker run --rm -v tradingbot-data:/data trading-bot status
```

Published image: `ghcr.io/algebrainx/trading-bot` (built from version tags). The image runs as a non-root user (uid 10001), the entrypoint is `python -m tradingbot`, and `/data` is the working directory and a volume: `state/`, `logs/` and `backtest-out/` land there and survive between runs. Pass secrets with `-e TRADINGBOT_API_KEY` (value taken from your shell), never with `ENV` in a Dockerfile.

**Windows note.** A named volume (as above) is the simplest option. For a bind mount use PowerShell syntax: `docker run --rm -v "${PWD}\data:/data" trading-bot backtest`. In Git Bash prefix the command with `MSYS_NO_PATHCONV=1` or write the container path as `//data`, otherwise Git Bash rewrites `/data` into a Windows path. On Linux, a bind-mounted directory must be writable by uid 10001 (`--user "$(id -u):$(id -g)"` is an easy fix).

## FAQ: why does my backtest look better than live?

Almost always, and for several compounding reasons:

1. **Costs.** Fees and spread are paid on every fill, and frequent traders pay them hundreds of times. The simulator charges `fee_bps` and `slippage_bps`; real conditions (thin books, fast markets, taker fees, funding) are usually worse than your assumption.
2. **Slippage and latency.** Real orders move the price against you and arrive late. A market order is not filled at the price on your screen, especially in the moment everyone else wants out.
3. **Overfitting.** Try enough parameters on one history and something will look great by chance. That result is a property of the past data, not of the market. The more variants you test, the less any single backtest means. Keep data aside that you never tuned on.
4. **Lookahead and leakage.** Using a bar's close to trade at that same bar's open, indicators that peek at the future, or survivorship in the data set all inflate results. This framework fills at the next open to remove the first one; the others are on you.
5. **Regime change.** A pattern that existed last year can vanish, and the market adapts to what works.
6. **Data quality.** Bad ticks, gaps, split/rollover errors and missing candles are not in a tidy CSV, but they are in production.
7. **Behaviour.** Live you will be tempted to intervene, and drawdowns feel different with real money.

Treat a backtest as a way to find bugs and obviously bad ideas, never as a forecast.

## Limitations

- Educational framework; the built-in strategies have no demonstrated edge. Synthetic data is a random walk with regimes and says nothing about real markets.
- Single symbol per run, bar-based (no tick data), one position per symbol. Stop-loss, take-profit, ATR stop and trailing stop are checked on bar closes, so a gap or intra-bar spike can exit worse than the stop level.
- The paper simulator is optimistic about liquidity: no partial fills, no market impact, no margin or borrow cost, no exchange downtime.
- Daily loss and rate limits use UTC days and bar timestamps.
- The live adapter is experimental, untested against real exchanges, spot/long-only/market-only, with no post-crash order reconciliation. Not a substitute for your own review and a testnet trial.
- No GUI, no portfolio-level (multi-asset) risk, no tax or regulatory handling. Check the rules that apply to you.

## Tests

```bash
python -m unittest discover -s tests
```

Standard library only; no network (the exchange and notification tests use a fake `ccxt` module and a local HTTP server). The suite covers indicators, no-lookahead fills, every risk limit, kill-switch halting and persistence across restarts, crash/restart without duplicate orders, paper-broker accounting (including a seeded randomized test that equity never drifts), config validation, every live gate, secret redaction and notifications. CI runs it on Ubuntu and Windows with Python 3.9 and 3.13.

## License

[MIT](LICENSE). Copyright (c) 2026 Imad Abu Shammah. See [DISCLAIMER.md](DISCLAIMER.md) and [SECURITY.md](SECURITY.md).
