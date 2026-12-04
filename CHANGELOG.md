# Changelog

All notable changes to this project are documented here. Format based on
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

### Added
- Strategies `bollinger_meanrev` (buy below the lower Bollinger Band, exit at the middle band) and
  `macd_momentum` (long while MACD is above its signal line), with pure-python `bollinger()` and `macd()`
  indicators tested against hand-computed values. Parameters are validated; documented in the README.
