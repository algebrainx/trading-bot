FROM python:3.12-slim

LABEL org.opencontainers.image.source="https://github.com/algebrainx/trading-bot"
LABEL org.opencontainers.image.licenses="MIT"
LABEL org.opencontainers.image.description="Safety-first paper-trading bot framework (educational, not financial advice)"

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=/app

RUN useradd --create-home --uid 10001 app \
    && mkdir /data && chown app /data

COPY tradingbot /app/tradingbot
COPY config.example.toml /app/config.example.toml

# state/, logs/ and backtest-out/ are created relative to the working directory
WORKDIR /data
VOLUME /data
USER app
ENTRYPOINT ["python", "-m", "tradingbot"]
CMD ["--help"]
