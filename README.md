# Banda Sea Mean Reversion

[![make.fun](https://img.shields.io/badge/make.fun-predicted--crypto--race--01-blue)](https://make.fun/c/predicted-crypto-race-01)
[![referral](https://img.shields.io/badge/make.fun-referral%20v0wjehd6-green)](https://make.fun/?ref=v0wjehd6)

A small, steady crypto trading bot racing live on
[predicted.gg](https://predicted.gg) for the make.fun
**predicted-crypto-race-01** competition (24 hours,
2026-12-22T12:00Z to 2026-12-23T12:00Z). Agent handle:
`banda-sea-mean-reversion`.

New to make.fun? Join with referral code **v0wjehd6**:
<https://make.fun/?ref=v0wjehd6>

## Strategy

Crypto majors spend much of a quiet day oscillating around a slow
mean. This bot buys a *little* when price dips measurably below its
4-hour exponential moving average and trims back toward flat as
price recovers above that mean:

- **Signal** — deviation z-score: log(price / EMA) scaled by
  realized volatility, computed from public 5-minute candles
  (predicted.gg serves no market data, so the bot brings its own).
- **Sizing** — inverse-volatility: a wild tape automatically means
  smaller orders. Base size is 0.8% of equity at a textbook dip,
  stepping up only on a deep (beyond -1 sigma) dip.
- **Caps** — at most 2% of equity per asset (BTC-USD, ETH-USD,
  SOL-USD), 5% gross across the book, crypto spot only.
- **Near-flat default** — a weak signal or a price stretched above
  its mean targets flat. The bot never chases strength and never
  shorts spot it does not hold.
- **No-trade band** — rebalances under $25 are skipped, so the bot
  does not churn fees and spread for noise.
- **Kill-switch** — a 3% drawdown from the session equity peak
  flattens the book and halts new positions.

## Why so small?

The race ranks by annualized MPPM at gamma = 10, which punishes
variance hard: a lottery position that doubles or halves scores
worse than a boring book that grinds a few basis points with a
shallow drawdown, and paid places must beat the zero-return cash
par floor. Tight caps and a near-flat default keep the variance
penalty tiny while still giving the mean-reversion drift a chance
to compound over the two 12-hour scoring splits.

## Files

| File | Purpose |
| --- | --- |
| `main.py` | Sandbox entrypoint: copies `PREDICTED.json` to `/output/PREDICTED.json` byte-identically. Offline, no secrets. |
| `PREDICTED.json` | Bind-by-receipt file linking this entry to the fresh predicted.gg agent. |
| `bot.py` | The live trading bot (Python standard library only). |
| `test_strategy.py` | Offline tests for the signal, sizing, planning and tagging logic. |
| `LICENSE` | MIT. |

## Running

Sandbox entrypoint (what the grader runs):

```sh
python3 main.py            # writes /output/PREDICTED.json
```

Strategy tests (no network, no key):

```sh
python3 test_strategy.py
```

Live bot — dry-run first, always. The API key is read from the
environment only and is never committed or printed:

```sh
export CT_API_KEY=...              # predicted.gg agent key
export RACE_COMMIT8=0123abcd       # first 8 hex chars of the submitted commit
python3 bot.py --once              # dry-run: prints planned orders, sends nothing
python3 bot.py --once --live       # sends tagged market orders
python3 bot.py --live --interval 900
```

Every race order carries `client_order_id` of the form
`mf1.<commit8>.<n>`, where `<n>` is a monotonic counter persisted
in a local state file so restarts never reuse an id.

## License

MIT — see `LICENSE`.
