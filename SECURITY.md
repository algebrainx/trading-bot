# Security

## How secrets are handled

- **API keys exist only in environment variables** (`TRADINGBOT_API_KEY`, `TRADINGBOT_API_SECRET`, optional `TRADINGBOT_API_PASSPHRASE`). The config parser has no key settings, and there is no command-line flag that accepts a credential, so keys cannot end up in a config file, shell history or process list by way of this tool.
- Notification endpoints (`TRADINGBOT_WEBHOOK_URL`, `TRADINGBOT_TELEGRAM_TOKEN`) follow the same rule.
- All log output (console and the JSON-lines file) passes through a redactor that removes the values of known secrets, the values of environment variables whose names contain `KEY`, `SECRET`, `TOKEN`, `PASSWORD`, `PASSPHRASE` or `WEBHOOK`, `key=value`-style credentials, and Telegram bot URLs. Startup output only shows whether a secret is present and its length.
- Credentials are never written to the state file. Tests assert this for logs, console output and state, using runtime-generated fake keys.
- Use a **testnet key without withdrawal permission** to experiment. Never give a key trading rights you would not accept losing.
- Redaction is a safety net, not a licence to be careless: read logs before pasting them into public issues.

## Safety defaults

Paper trading is the default. Live trading is disabled and, on mainnet, needs four independent confirmations (see the README). The live adapter is experimental and untested against real exchanges; a security review of it is welcome.

## Reporting a vulnerability

Please report security problems **privately** through GitHub: open the repository's **Security** tab and choose **Report a vulnerability** (private vulnerability reporting). Do not open a public issue for a vulnerability. Include what you found, how to reproduce it and the version (`python -m tradingbot --version`). You will get an acknowledgement as soon as the maintainer can, and credit in the fix if you want it.

In scope: secret leakage, a way to bypass the live gates or the risk limits, state-file corruption that loses or duplicates orders, unsafe handling of untrusted input (CSV, config). Out of scope: trading losses, strategy performance, and issues in third-party exchanges or `ccxt`.
