# Torn stock monitor

A Discord bot that watches my stock portfolio in [Torn](https://www.torn.com), the browser game, and pings me when it's
worth selling.

Torn has a working stock market with a 0.1% tax on every sale, and checking it by hand gets old fast. This polls the
Torn API every few seconds, works out what I'd actually walk away with after tax, and posts to a Discord channel when a
holding crosses a profit line I set.

## What it does

- **Profit alerts after tax.** When a single stock's net profit (after the 0.1% sale tax) passes your threshold, the
  bot posts an embed with the gross profit, the tax and the net, and plays a sound on Windows. A separate alert fires
  when the whole portfolio crosses a bigger line.
- **Technical read on each stock**, from its own price history:
  - 10 vs 30 period moving average crossover
  - 14 period RSI, flagged as overbought or oversold
  - where today's price sits as a percentile of its history
  - nearest support and resistance levels
- **Trend and volatility** across the market, plus a "recovery candidate": the least volatile stock that's currently
  trending down, which is the one most likely to bounce.
- **History.** Prices, alerts and a portfolio snapshot every five minutes go into a local TinyDB file, and anything
  older than 30 days is cleaned out automatically.

## Running it

```
pip install -r requirements.txt
```

Set three environment variables:

| Variable | Where to get it |
|---|---|
| `TORN_API_KEY` | Torn, Preferences, API keys (a limited key is enough) |
| `DISCORD_BOT_TOKEN` | Discord Developer Portal, your application, Bot |
| `DISCORD_CHANNEL_ID` | right-click the channel in Discord with Developer Mode on, Copy ID |

Then `python torn_stock_monitor.py`. The thresholds, the tax rate and the polling interval are constants at the top
of the file.

## Notes

- The technical indicators are built from the prices this bot has seen, so they get more useful the longer it runs.
  For the first few minutes there isn't enough history to say anything.
- The signals are just signals. Torn's market is driven by players, and none of this predicts it.
