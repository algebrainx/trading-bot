# trading-bot

**Ein Framework für algorithmische Trading-Bots mit Sicherheit an erster Stelle: standardmäßig Paper Trading, Risikomanagement vor der Strategie, ein Kill-Switch, der den Bot anhält, bis du ihn manuell zurücksetzt.**
Der Kern besteht nur aus der Python-Standardbibliothek (3.9+), ohne Abhängigkeiten, vollständig getestet, läuft offline.

*English: [README.md](README.md)*

> [!CAUTION]
> **Beim Handeln kannst du dein gesamtes Geld verlieren. Dies ist Lernsoftware und keine Anlageberatung.**
> - **Paper Trading ist der Standard. Live-Handel ist ausgeschaltet** und braucht mehrere bewusste Schritte.
> - Der Börsen-Adapter ist **experimentell und wurde NICHT gegen eine echte Börse getestet**, nur gegen ein simuliertes `ccxt`-Objekt.
> - **Kein Ergebnis in diesem Repository ist ein Renditeversprechen.** Alle Zahlen stammen aus zufälligen *synthetischen* Daten. Auch gute Backtests sagen wenig über die Zukunft.
> - Der Risikomanager begrenzt Schäden, er verhindert keine Verluste. Fehler, schlechte Daten, Ausfälle, Kurslücken und deine eigenen Einstellungen können Geld kosten.
> - Du allein bist für das verantwortlich, was du ausführst. Siehe [DISCLAIMER.md](DISCLAIMER.md) (englisch). Bereitgestellt "wie besehen" unter der [MIT-Lizenz](LICENSE).

## Schnellstart: Backtest in 60 Sekunden

Voraussetzung: Python 3.9 oder neuer. Keine Installation, keine Abhängigkeiten.

```bash
git clone https://github.com/algebrainx/trading-bot.git
cd trading-bot
python -m tradingbot backtest
```

Der Befehl erzeugt deterministische synthetische Daten (gleicher Seed, gleiches Ergebnis), lässt `sma_cross` durch die komplette Risiko-Pipeline laufen und schreibt `backtest-out/trades.csv`, `equity.csv` und `summary.json`.

```text
$ python -m tradingbot backtest
WARNING DATA IS SYNTHETIC (random numbers, not a market). Results mean nothing about real trading.
CRITICAL KILL SWITCH: drawdown 15.45% >= max_drawdown 15.00%
== Run summary (SYNTHETIC data - not a real market) ==
  status                     halted
  final equity               8602.13
  total return               -13.98 %
  max drawdown               15.48 %
  kill switch                TRIPPED: drawdown 15.45% >= max_drawdown 15.00%
```

Das ist echte Ausgabe und genau der Punkt: Auf Zufallsdaten hat eine Trendstrategie keinen Vorteil, zahlt bei jedem Hin und Her Gebühren, und der Bot stoppt sich selbst am konfigurierten Verlustlimit, statt zu hoffen.

Weitere Beispiele:

```bash
python -m tradingbot strategies                                   # eingebaute Strategien
python -m tradingbot backtest --strategy rsi_reversion --seed 7 --bars 3000
python -m tradingbot backtest --config config.example.toml --stop-loss 0.03
python -m tradingbot sample-data --bars 500 --out sample.csv      # synthetische Beispieldatei
python -m tradingbot backtest --csv sample.csv --timeframe 1h     # eigene CSV (timestamp,open,high,low,close,volume)
```

Paper Trading mit gespeichertem Zustand (spielt die Daten Kerze für Kerze ab, als wären sie live):

```bash
python -m tradingbot paper --max-bars 200 --quiet   # stoppt nach 200 Kerzen
python -m tradingbot status                          # Cash, Positionen, Kill-Switch ansehen
python -m tradingbot paper --quiet                   # setzt fort, keine doppelten Orders
```

Kill-Switch zurücksetzen (nur nach eigener Prüfung der Lage):

```bash
python -m tradingbot reset-killswitch --state state/paper-state.json
```

Befehle: `backtest`, `paper`, `status`, `reset-killswitch`, `strategies`, `sample-data`, `live` (experimentell). Exit-Codes: `0` ok, `1` Fehler, `2` verweigert (Live-Gates), `3` vom Kill-Switch angehalten.

## Sicherheitsmodell

Jede Order läuft durch den Risikomanager. Die Prüfungen laufen in dieser Reihenfolge, die erste zutreffende gewinnt:

| Schutz | Wirkung | Konfiguration (Standard) |
|---|---|---|
| **Paper als Standard** | `backtest` und `paper` simulieren nur und können keine Börse erreichen | n/a |
| **Max-Drawdown-Kill-Switch** | Drawdown vom Höchststand erreicht das Limit: alles verkaufen, dann anhalten, bis `reset-killswitch` ausgeführt wird. Wird im Zustand gespeichert und überlebt Neustarts. Eine Kurserholung schaltet nicht wieder ein | `risk.max_drawdown` (0.15) |
| **Tagesverlust-Limit** | Verlust gegenüber Tagesbeginn (UTC) erreicht das Limit: alles verkaufen, keine neuen Einstiege bis zum nächsten UTC-Tag | `risk.daily_loss_limit` (0.03) |
| **Stop-Loss / Take-Profit** | Pro Position gegenüber dem Einstandskurs, geprüft zum Kerzenschluss | `risk.stop_loss` (0.05), `risk.take_profit` (0.10) |
| **Max. Positionsgröße** | Positionswert wird nie über diesem Anteil des Eigenkapitals angestrebt, egal wie sicher die Strategie ist | `risk.max_position_fraction` (0.25) |
| **Max. Ordervolumen** | Harte Obergrenze pro Order, die Exposure aufbaut; größere Orders werden verkleinert und protokolliert | `risk.max_order_notional` (1000) |
| **Order-Raten** | Höchstens N Orders pro 60 s und pro UTC-Tag (in Kerzenzeit gemessen) | `risk.max_orders_per_minute` (5), `risk.max_orders_per_day` (50) |
| **Mindest-Cash-Puffer** | Käufe werden verkleinert oder abgelehnt, damit Cash über diesem Anteil des Eigenkapitals bleibt | `risk.min_cash_buffer` (0.10) |
| **Symbol-Allowlist** | Orders für andere Symbole werden abgelehnt; eine leere Liste lehnt alles ab | `risk.allowed_symbols` |
| **Kein Leerverkauf** | Short-Signale werden auf "flat" begrenzt, außer es ist ausdrücklich erlaubt | `risk.allow_short` (false) |
| **Kein Lookahead** | Eine Order vom Schluss der Kerze *t* wird zum Eröffnungskurs der Kerze *t+1* ausgeführt, nie früher, auch nicht nach einem Neustart | eingebaut |
| **Idempotente Order-IDs** | IDs entstehen aus Symbol und Kerzenzeit; eine wiederholte Kerze kann keine zweite Order erzeugen | eingebaut |
| **Atomarer Zustand** | Zustand wird in eine Temp-Datei geschrieben und umbenannt; eine defekte Datei stoppt den Bot, statt überschrieben zu werden | eingebaut |
| **Geheimnisse** | API-Schlüssel nur aus Umgebungsvariablen, in jeder Logzeile maskiert, nie im Zustand gespeichert | siehe [SECURITY.md](SECURITY.md) |
| **Live-Gates** | Nur Sandbox, außer vier getrennte Hürden werden genommen; harte Order-Obergrenze im Adapter | unten |

Ausstiege (Kill-Switch, Tagesverlust, Stop-Loss, Take-Profit, ein Signal, das eine Position schließt) werden nie durch Raten-Limits, Obergrenzen oder die Allowlist blockiert. Jedes Veto wird mit Begründung protokolliert (`RISK VETO [regel] detail`).

## Live-Modus (EXPERIMENTELL)

> [!WARNING]
> **Der Live-Adapter wurde mit keiner echten Börse getestet, weder Sandbox noch Mainnet.** Er ist nur gegen ein simuliertes `ccxt`-Objekt unit-getestet (Spot, nur Long, Market-Orders). Betrachte ihn als Code zum Prüfen und Weiterentwickeln, nicht als etwas, dem du Geld anvertraust. Nutzung auf eigenes Risiko.

Benötigt `pip install ccxt` (optional). Standardmäßig läuft `live` nur gegen Sandbox/Testnet und verlangt `live.enabled = true` in der Konfiguration sowie `TRADINGBOT_API_KEY` und `TRADINGBOT_API_SECRET` in der Umgebung. Schlüssel werden nie aus Dateien oder Kommandozeilen-Argumenten gelesen.

**Mainnet (echtes Geld)** verlangt **alle** vier Hürden, sonst startet der Bot nicht und nennt die fehlenden:

1. `--live`
2. `--i-understand-the-risks`
3. Umgebungsvariable `TRADINGBOT_ALLOW_MAINNET=yes`
4. `live.confirm_phrase` in der Konfiguration (mindestens 12 Zeichen), die beim Start in einer interaktiven Abfrage **exakt** eingetippt werden muss

Jede Order, die Exposure aufbaut, ist im Adapter hart durch `live.max_order_notional` begrenzt (Standard 25), unabhängig vom Risikomanager.

## Docker

```bash
docker build -t trading-bot .
docker run --rm -v tradingbot-data:/data trading-bot backtest
docker run --rm -v tradingbot-data:/data trading-bot paper --max-bars 200 --quiet
```

Das Image läuft als Nicht-Root-Nutzer (uid 10001); `/data` ist Arbeitsverzeichnis und Volume (dort liegen `state/`, `logs/`, `backtest-out/`). Veröffentlicht als `ghcr.io/algebrainx/trading-bot`.

**Windows-Hinweis:** Ein benanntes Volume (wie oben) ist am einfachsten. Für einen Bind-Mount in PowerShell: `docker run --rm -v "${PWD}\data:/data" trading-bot backtest`. In Git Bash `MSYS_NO_PATHCONV=1` voranstellen oder den Container-Pfad als `//data` schreiben, sonst wandelt Git Bash `/data` in einen Windows-Pfad um.

## Warum sieht mein Backtest besser aus als live?

Fast immer aus mehreren Gründen zugleich: **Kosten** (Gebühren und Spread bei jeder Ausführung), **Slippage und Latenz** (echte Orders werden schlechter und später gefüllt), **Overfitting** (wer genug Parameter auf einer Historie probiert, findet zufällig etwas Schönes), **Lookahead** (Informationen nutzen, die man zum Handelszeitpunkt nicht hatte), **Marktphasen-Wechsel**, **Datenqualität** und **Verhalten** (live greift man ein). Ein Backtest hilft, Fehler und offensichtlich schlechte Ideen zu finden, er ist keine Prognose.

## Weitere Dokumentation

Architektur, Konfigurationsreferenz, eigene Strategien schreiben und Einschränkungen stehen ausführlich in der [englischen README](README.md). Konfigurationsbeispiel: [config.example.toml](config.example.toml). Tests: `python -m unittest discover -s tests`.

## Lizenz

[MIT](LICENSE). Copyright (c) 2026 Imad Abu Shammah.
