#!/usr/bin/env python3
"""Offline tests for the Banda Sea Mean Reversion maths.

No network, no API key: every check runs on synthetic price series
so the strategy logic can be verified before a single live order.
Run with: python3 test_strategy.py
"""

from __future__ import annotations

import math
import tempfile
from pathlib import Path

import bot


def series(start: float, drift: float, wiggle: float, n: int = 180) -> list[float]:
    return [
        start * math.exp(drift * i + wiggle * math.sin(i / 6.0))
        for i in range(n)
    ]


def check(name: str, condition: bool) -> None:
    print(f"{'PASS' if condition else 'FAIL'}  {name}")
    if not condition:
        raise SystemExit(f"test failed: {name}")


def main() -> int:
    flat = series(100.0, 0.0, 0.002)
    rising = series(100.0, 0.001, 0.002)
    dipping = series(100.0, 0.0, 0.002)[:-1] + [94.0]

    check("ema of a flat series is the level",
          abs(bot.ema([50.0] * 30, 10) - 50.0) < 1e-9)
    check("rising tape sits above its mean",
          bot.deviation_zscore(rising) > 0)
    check("sharp dip sits below its mean",
          bot.deviation_zscore(dipping) < -0.5)
    check("flat tape has a small z-score",
          abs(bot.deviation_zscore(flat)) < 1.0)

    check("stretched price targets flat",
          bot.target_weight(1.2, 0.004) == 0.0)
    check("mild dip buys a little",
          0 < bot.target_weight(-0.4, 0.004) <= bot.MAX_WEIGHT_PER_ASSET)
    check("deep dip buys more than a mild dip",
          bot.target_weight(-1.8, 0.004) > bot.target_weight(-0.4, 0.004))
    check("wild volatility shrinks the position",
          bot.target_weight(-1.8, 0.02) < bot.target_weight(-1.8, 0.004))
    check("per-asset cap is never breached",
          bot.target_weight(-9.0, 0.0001) <= bot.MAX_WEIGHT_PER_ASSET)

    capped = bot.cap_gross({"BTC-USD": 0.02, "ETH-USD": 0.02, "SOL-USD": 0.02})
    check("gross cap scales the book down",
          abs(sum(capped.values()) - bot.MAX_GROSS_WEIGHT) < 1e-12)
    check("small book passes the gross cap untouched",
          bot.cap_gross({"BTC-USD": 0.01}) == {"BTC-USD": 0.01})

    check("qty formatting rounds down",
          bot.format_qty(0.1234569, 6) == "0.123456")
    check("qty formatting trims trailing zeros",
          bot.format_qty(2.5000, 4) == "2.5")

    orders = bot.plan_orders(
        equity_usd=100_000.0,
        prices={"BTC-USD": 50_000.0, "ETH-USD": 3_000.0, "SOL-USD": 150.0},
        holdings={"ETH-USD": 1.0},
        weights={"BTC-USD": 0.01, "ETH-USD": 0.0, "SOL-USD": 0.0},
    )
    by_symbol = {order.symbol: order for order in orders}
    check("dip target becomes a buy", by_symbol["BTC-USD"].side == "buy")
    check("buy notional is near the 1% target",
          abs(by_symbol["BTC-USD"].notional_usd - 1_000.0) < 60.0)
    check("zero target flattens the holding exactly",
          by_symbol["ETH-USD"].side == "sell"
          and by_symbol["ETH-USD"].qty == "1")
    check("flat asset with no holding sends nothing",
          "SOL-USD" not in by_symbol)

    dust = bot.plan_orders(
        equity_usd=100_000.0,
        prices={"BTC-USD": 50_000.0},
        holdings={"BTC-USD": 0.02},
        weights={"BTC-USD": 0.0101},
    )
    check("inside the no-trade band nothing is sent", dust == [])

    with tempfile.TemporaryDirectory() as tmp:
        state = Path(tmp) / "state.json"
        tagger = bot.Tagger("0123abcd", state_path=state)
        check("first tag is mf1.<commit8>.1",
              tagger.next_tag() == "mf1.0123abcd.1")
        check("counter is monotonic",
              tagger.next_tag() == "mf1.0123abcd.2")
        resumed = bot.Tagger("0123abcd", state_path=state)
        check("counter survives a restart",
              resumed.next_tag() == "mf1.0123abcd.3")
    try:
        bot.Tagger("not-hex!")
        check("bad commit8 is refused", False)
    except ValueError:
        check("bad commit8 is refused", True)

    print("all strategy tests passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
