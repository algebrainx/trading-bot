# Disclaimer

**trading-bot is educational software. It is not financial, investment, legal or tax advice, and nothing in this repository is a recommendation to buy or sell anything.**

- **Risk of loss.** Trading financial instruments, especially leveraged or crypto assets, can result in the loss of all of your capital and, with leverage or shorting, more than your capital. Past or simulated results (backtests, paper trading, the synthetic data used in the examples) do not predict future results and are not performance claims.
- **No warranty.** The software is provided "as is", without warranty of any kind (see the [MIT license](LICENSE)). It contains bugs you have not found yet. The authors and contributors are not liable for any loss or damage arising from its use.
- **Paper by default.** Live trading is disabled unless you deliberately pass several explicit gates. The exchange adapter is **experimental and has not been tested against any real exchange.** If you enable it, you do so entirely at your own risk and responsibility.
- **Risk controls are not guarantees.** Stop-losses, loss limits and the kill switch reduce but do not eliminate risk. Gaps, outages, exchange errors, slippage and software faults can cause losses beyond any configured limit.
- **Your responsibility.** You are responsible for your credentials, your configuration, your testing, and for complying with the laws, exchange terms and tax obligations that apply to you. Automated trading may be restricted or regulated where you live.
- **Third parties.** The optional `ccxt` library and any exchange you connect to are separate products with their own terms and risks.

If you do not understand these risks, do not use this software with real money.
