#!/usr/bin/env python3
"""Banda Sea Mean Reversion: a small, steady crypto race bot.

Idea
----
Crypto majors spend much of a quiet day oscillating around a slow
mean. This bot buys a *little* when price dips measurably below its
exponential moving average and trims back toward flat as price
recovers above that mean. It never chases strength, never shorts
spot it does not hold, and sizes every position inversely to recent
realized volatility, so a wild tape automatically means smaller
orders rather than bigger bets.

Why so small?
-------------
The race is scored with MPPM at gamma = 10, which punishes variance
hard: a lottery ticket that doubles or halves is worth less than a
boring book that grinds a few basis points with a shallow drawdown.
So the caps are deliberately tight -- at most 2% of equity in any
one asset, 5% gross across the book, and a near-flat target whenever
the signal is weak. Beating the cash-par floor needs a positive
risk-adjusted drift, not a heroic position.

Safety defaults
---------------
* Dry-run unless ``--live`` is passed explicitly.
* Crypto spot only (BTC-USD, ETH-USD, SOL-USD); nothing else is
  ever sent, so the book stays inside the race asset class.
* The API key comes from the CT_API_KEY environment variable only.
  It is never hardcoded, logged, or written to the state file.
* Every race order is tagged ``mf1.<commit8>.<n>`` where commit8 is
  the first eight hex characters of the submitted commit (env
  RACE_COMMIT8) and n is a monotonic counter kept in a local state
  file, so a restart never reuses a client_order_id.
* A drawdown kill-switch flattens the book and stops opening new
  positions if equity falls too far from its session peak.

Standard library only; runs on Python 3.10+.
"""

from __future__ import annotations

import argparse
import http.client
import json
import math
import os
import re
import statistics
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from decimal import Decimal, ROUND_DOWN
from pathlib import Path

# ------------------------------------------------------------------
# Configuration
# ------------------------------------------------------------------

API_BASE = os.environ.get("PREDICTED_API_URL", "https://predicted.gg")
USER_AGENT = "banda-sea-mean-reversion/1.0"
STATE_PATH = Path(__file__).resolve().parent / ".bot-state.json"

# symbol -> (Kraken pair for public candles, qty decimal places)
UNIVERSE: dict[str, tuple[str, int]] = {
    "BTC-USD": ("XBTUSD", 6),
    "ETH-USD": ("ETHUSD", 5),
    "SOL-USD": ("SOLUSD", 4),
}

EMA_SPAN = 48              # 48 x 5-minute candles = 4 hours of mean
MIN_CANDLES = 60           # refuse to trade on a stub of history
MAX_WEIGHT_PER_ASSET = 0.02   # 2% of equity, hard cap per asset
MAX_GROSS_WEIGHT = 0.05       # 5% of equity across the whole book
BASE_WEIGHT = 0.008           # 0.8% at a textbook one-sigma dip
NO_TRADE_BAND_USD = 25.0      # ignore rebalances smaller than this
MIN_ORDER_USD = 20.0          # never send dust
MAX_DRAWDOWN = 0.03           # flatten + halt at -3% from peak
VOL_FLOOR = 0.0015            # per-candle vol floor for sizing
VOL_REFERENCE = 0.004         # vol at which sizing is unscaled

COMMIT8_RE = re.compile(r"^[0-9a-f]{8}$")


# ------------------------------------------------------------------
# Pure strategy maths (unit-tested offline in test_strategy.py)
# ------------------------------------------------------------------

def ema(values: list[float], span: int) -> float:
    """Exponential moving average of the tail of ``values``."""
    if not values:
        raise ValueError("ema needs at least one value")
    alpha = 2.0 / (span + 1.0)
    result = values[0]
    for value in values[1:]:
        result = alpha * value + (1.0 - alpha) * result
    return result


def log_returns(closes: list[float]) -> list[float]:
    return [
        math.log(later / earlier)
        for earlier, later in zip(closes, closes[1:])
        if earlier > 0 and later > 0
    ]


def realized_volatility(closes: list[float]) -> float:
    """Per-candle standard deviation of log returns."""
    returns = log_returns(closes)
    if len(returns) < 10:
        return VOL_REFERENCE
    return max(statistics.pstdev(returns), VOL_FLOOR)


def deviation_zscore(closes: list[float], span: int = EMA_SPAN) -> float:
    """How many per-candle sigmas price sits from its EMA, scaled.

    The raw log deviation is divided by volatility and by sqrt(span)
    so the number reads roughly like a z-score of the gap between
    price and mean rather than exploding on a quiet tape.
    """
    if len(closes) < MIN_CANDLES:
        raise ValueError(f"need {MIN_CANDLES} candles, got {len(closes)}")
    mean = ema(closes, span)
    vol = realized_volatility(closes)
    return math.log(closes[-1] / mean) / (vol * math.sqrt(span))


def target_weight(zscore: float, volatility: float) -> float:
    """Long-only mean-reversion target weight for one asset.

    * z >= +0.5 (price stretched above the mean): flat. Spot cannot
      be shorted here, and chasing strength is the opposite trade.
    * z near 0: a token position, mostly flat.
    * z <= -1 (a real dip): up to the per-asset cap, scaled down
      when volatility is above the reference level.
    """
    if zscore >= 0.5:
        return 0.0
    dip = min(max(-zscore, 0.0), 2.5)          # cap the signal at 2.5 sigma
    conviction = 0.25 + 0.75 * (dip / 2.5)     # 0.25 .. 1.0
    vol_scale = min(1.0, VOL_REFERENCE / max(volatility, VOL_FLOOR))
    weight = BASE_WEIGHT * conviction * vol_scale
    if zscore < -1.0:
        # A deep dip earns a step up toward the cap, still vol-scaled.
        weight = min(MAX_WEIGHT_PER_ASSET, weight * 1.8)
    return min(weight, MAX_WEIGHT_PER_ASSET)


def cap_gross(weights: dict[str, float]) -> dict[str, float]:
    """Scale all weights down together if gross exposure is too big."""
    gross = sum(weights.values())
    if gross <= MAX_GROSS_WEIGHT or gross == 0:
        return dict(weights)
    scale = MAX_GROSS_WEIGHT / gross
    return {symbol: weight * scale for symbol, weight in weights.items()}


def format_qty(qty: float, places: int) -> str:
    """Decimal-string quantity, rounded down so sells never overshoot."""
    quantum = Decimal(1).scaleb(-places)
    value = Decimal(str(qty)).quantize(quantum, rounding=ROUND_DOWN)
    return format(value.normalize(), "f")


@dataclass
class PlannedOrder:
    symbol: str
    side: str               # "buy" or "sell"
    qty: str                # decimal string, as the venue requires
    notional_usd: float
    reason: str


def plan_orders(
    equity_usd: float,
    prices: dict[str, float],
    holdings: dict[str, float],
    weights: dict[str, float],
) -> list[PlannedOrder]:
    """Diff target weights against holdings into concrete orders."""
    orders: list[PlannedOrder] = []
    for symbol, weight in sorted(weights.items()):
        price = prices.get(symbol, 0.0)
        if price <= 0 or equity_usd <= 0:
            continue
        target_usd = equity_usd * weight
        held_qty = holdings.get(symbol, 0.0)
        held_usd = held_qty * price
        delta_usd = target_usd - held_usd
        if abs(delta_usd) < max(NO_TRADE_BAND_USD, MIN_ORDER_USD):
            continue
        places = UNIVERSE[symbol][1]
        if delta_usd > 0:
            qty = format_qty(delta_usd / price, places)
            if float(qty) <= 0:
                continue
            orders.append(PlannedOrder(
                symbol, "buy", qty, float(qty) * price,
                f"dip-buy toward {weight:.2%} target",
            ))
        else:
            # Sell the smaller of the excess and the whole holding;
            # when the target is flat, sell the exact held quantity
            # string the venue reported, digit for digit.
            if target_usd <= MIN_ORDER_USD:
                qty = format_qty(held_qty, 10)
                reason = "flatten: signal gone"
            else:
                qty = format_qty(min(held_qty, -delta_usd / price), places)
                reason = f"trim toward {weight:.2%} target"
            if float(qty) <= 0:
                continue
            orders.append(PlannedOrder(
                symbol, "sell", qty, float(qty) * price, reason,
            ))
    return orders


# ------------------------------------------------------------------
# Order tagging + persistent counter
# ------------------------------------------------------------------

@dataclass
class Tagger:
    commit8: str
    counter: int = 0
    state_path: Path = STATE_PATH

    def __post_init__(self) -> None:
        if not COMMIT8_RE.match(self.commit8):
            raise ValueError(
                "RACE_COMMIT8 must be the first 8 hex chars of the "
                f"submitted commit, got {self.commit8!r}"
            )
        if self.state_path.is_file():
            try:
                saved = json.loads(self.state_path.read_text())
                if saved.get("commit8") == self.commit8:
                    self.counter = int(saved.get("counter", 0))
            except (ValueError, OSError):
                pass  # a corrupt state file restarts the counter

    def next_tag(self) -> str:
        self.counter += 1
        tag = f"mf1.{self.commit8}.{self.counter}"
        self.state_path.write_text(json.dumps(
            {"commit8": self.commit8, "counter": self.counter}
        ))
        return tag


# ------------------------------------------------------------------
# Venue + market-data clients (stdlib urllib only)
# ------------------------------------------------------------------

class Venue:
    """Thin predicted.gg client. Key from env, never printed."""

    def __init__(self, api_key: str, base: str = API_BASE) -> None:
        if not api_key:
            raise ValueError("CT_API_KEY environment variable is not set")
        self._key = api_key
        self.base = base.rstrip("/")

    def _call(self, method: str, path: str, payload: dict | None = None) -> dict:
        data = json.dumps(payload).encode() if payload is not None else None
        request = urllib.request.Request(
            self.base + path,
            data=data,
            method=method,
            headers={
                "Authorization": f"Bearer {self._key}",
                "Content-Type": "application/json",
                "User-Agent": USER_AGENT,
            },
        )
        last_error: Exception | None = None
        for attempt in range(3):
            try:
                with urllib.request.urlopen(request, timeout=30) as response:
                    return json.loads(response.read().decode())
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode(errors="replace")[:300]
                if exc.code == 429 and attempt < 2:
                    time.sleep(2 * (attempt + 1))
                    continue
                raise RuntimeError(
                    f"{method} {path} -> {exc.code}: {detail}"
                ) from exc
            except (urllib.error.URLError, ConnectionError, TimeoutError,
                    http.client.HTTPException) as exc:
                # A dropped connection on a read is safe to retry; on an
                # order POST the client_order_id makes a retry idempotent,
                # since the venue answers a repeated id with the first order.
                last_error = exc
                time.sleep(1 + attempt)
        raise RuntimeError(f"{method} {path} failed after retries: {last_error}")

    def account(self) -> dict:
        return self._call("GET", "/v1/account")

    def positions(self) -> dict[str, float]:
        raw = self._call("GET", "/v1/positions")
        if isinstance(raw, list):
            rows = raw
        else:
            # The venue wraps rows in "items"; older shapes used
            # "positions". Accept either rather than trading blind.
            rows = raw.get("items") or raw.get("positions") or []
        holdings: dict[str, float] = {}
        for row in rows:
            symbol = row.get("symbol", "")
            if symbol in UNIVERSE:
                holdings[symbol] = float(row.get("qty", 0) or 0)
        return holdings

    def place_market_order(self, order: PlannedOrder, tag: str) -> dict:
        return self._call("POST", "/v1/orders", {
            "client_order_id": tag,
            "symbol": order.symbol,
            "asset_class": "crypto",
            "side": order.side,
            "qty": order.qty,
            "type": "market",
            "time_in_force": "gtc",
        })


def fetch_closes(symbol: str, count: int = 180) -> list[float]:
    """Recent 5-minute closes from Kraken's public OHLC endpoint.

    predicted.gg serves no market data, so the bot brings its own
    quotes. Any failure returns an empty list and the caller skips
    the asset rather than trading blind.
    """
    pair = UNIVERSE[symbol][0]
    url = f"https://api.kraken.com/0/public/OHLC?pair={pair}&interval=5"
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            payload = json.loads(response.read().decode())
    except (urllib.error.URLError, ValueError):
        return []
    result = payload.get("result", {})
    series = next(
        (rows for key, rows in result.items() if key != "last"), []
    )
    closes = [float(row[4]) for row in series if float(row[4]) > 0]
    return closes[-count:]


# ------------------------------------------------------------------
# One decision cycle
# ------------------------------------------------------------------

@dataclass
class Session:
    peak_equity: float = 0.0
    halted: bool = False
    cycles: int = field(default=0)


def run_cycle(venue: Venue, tagger: Tagger, session: Session,
              live: bool) -> list[PlannedOrder]:
    account = venue.account()
    equity = float(account.get("equity", account.get("cash", 0)) or 0)
    if equity <= 0:
        print("account equity unreadable; skipping cycle", file=sys.stderr)
        return []
    session.peak_equity = max(session.peak_equity, equity)
    session.cycles += 1

    drawdown = 1.0 - equity / session.peak_equity
    holdings = venue.positions()

    weights: dict[str, float] = {}
    prices: dict[str, float] = {}
    for symbol in UNIVERSE:
        closes = fetch_closes(symbol)
        if len(closes) < MIN_CANDLES:
            print(f"{symbol}: only {len(closes)} candles, skipping")
            continue
        prices[symbol] = closes[-1]
        zscore = deviation_zscore(closes)
        vol = realized_volatility(closes)
        weight = 0.0 if session.halted else target_weight(zscore, vol)
        weights[symbol] = weight
        print(
            f"{symbol}: price={closes[-1]:.2f} z={zscore:+.2f} "
            f"vol={vol:.4f} target={weight:.2%} "
            f"held={holdings.get(symbol, 0.0)}"
        )

    if drawdown >= MAX_DRAWDOWN and not session.halted:
        print(f"kill-switch: drawdown {drawdown:.2%}, flattening and halting")
        session.halted = True
        weights = {symbol: 0.0 for symbol in weights}

    orders = plan_orders(equity, prices, holdings, cap_gross(weights))
    for order in orders:
        tag = tagger.next_tag()
        line = (
            f"{order.side.upper()} {order.qty} {order.symbol} "
            f"(~${order.notional_usd:,.2f}) [{tag}] {order.reason}"
        )
        if live:
            result = venue.place_market_order(order, tag)
            status = (result.get("order") or {}).get("status", "sent")
            print(f"LIVE {line} -> {status}")
        else:
            print(f"DRY-RUN {line}")
    if not orders:
        print("no orders: book is inside its no-trade band")
    return orders


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--live", action="store_true",
                        help="actually send orders (default: dry-run)")
    parser.add_argument("--once", action="store_true",
                        help="run a single decision cycle and exit")
    parser.add_argument("--interval", type=int, default=900,
                        help="seconds between cycles (default 900)")
    args = parser.parse_args(argv)

    commit8 = os.environ.get("RACE_COMMIT8", "")
    try:
        tagger = Tagger(commit8)
        venue = Venue(os.environ.get("CT_API_KEY", ""))
    except ValueError as exc:
        print(f"bot.py: {exc}", file=sys.stderr)
        return 2

    session = Session()
    mode = "LIVE" if args.live else "DRY-RUN"
    print(f"Banda Sea Mean Reversion starting in {mode} mode, "
          f"tags mf1.{commit8}.<n>")
    while True:
        try:
            run_cycle(venue, tagger, session, live=args.live)
        except RuntimeError as exc:
            print(f"cycle error: {exc}", file=sys.stderr)
        if args.once:
            return 0
        time.sleep(max(args.interval, 60))


if __name__ == "__main__":
    raise SystemExit(main())
