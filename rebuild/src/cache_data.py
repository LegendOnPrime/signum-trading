"""Cache market data to disk once so the portfolio backtest can iterate for free.

Fetches, for the top-100-by-market-cap assets that are tradeable as Hyperliquid perps:
  - daily OHLCV candles
  - hourly funding rates
  - each market's maximum leverage (written once to data/max_leverage.json)

Market-cap ranking comes from CoinGecko's free API, because Hyperliquid's own
API exposes no market-cap field and the TR-GC-Crypto-LS-7 spec explicitly says
"sort by market rank ascending, take the first 100 rows".

KNOWN BIAS: CoinGecko gives ranks as of TODAY, not as of each historical bar.
The real bot saw the rank live on each run. Using today's ranks leaks
survivorship/look-ahead into the universe definition (a coin that mooned into
the top 100 this year looks like it was always eligible). Flagged rather than
silently ignored; results should be read with that caveat.

CACHE FORMAT: plain Python lists of int/float only -- deliberately NOT pandas
objects. The previous cache pickled DataFrames under pandas 3.x, and when
pandas had to be pinned below 3 (Smart App Control blocks 3.x's unsigned
binaries; see requirements.txt) every one of those files became unreadable:
the candle rows carry a string symbol column, which pandas 3 stores in a
StringDtype that pandas 2 cannot unpickle. Primitives survive any version.

Resumable: skips coins already cached, so an interrupted run can be re-run.
"""
import json
import os
import pickle
import time

import requests

from hyperliquid_data import (
    get_perp_universe,
    get_candles_chunked,
    get_funding_history,
    get_max_leverage,
)

DAYS = 730
DATA_DIR = os.path.join(os.path.dirname(__file__), "..", "data")
CACHE_DIR = os.path.join(DATA_DIR, "cache_v2")
RANKS_PATH = os.path.join(DATA_DIR, "universe_ranks.json")
LEVERAGE_PATH = os.path.join(DATA_DIR, "max_leverage.json")
COINGECKO_URL = "https://api.coingecko.com/api/v3/coins/markets"


def fetch_market_cap_ranks(pages: int = 2) -> dict[str, int]:
    """symbol (upper) -> market_cap_rank, from CoinGecko's free endpoint."""
    ranks: dict[str, int] = {}
    for page in range(1, pages + 1):
        params = {
            "vs_currency": "usd",
            "order": "market_cap_desc",
            "per_page": 250,
            "page": page,
        }
        resp = requests.get(COINGECKO_URL, params=params, timeout=30)
        resp.raise_for_status()
        for row in resp.json():
            rank = row.get("market_cap_rank")
            sym = (row.get("symbol") or "").upper()
            if rank and sym and sym not in ranks:
                ranks[sym] = rank
        time.sleep(3)  # free tier is strict
    return ranks


def hl_symbol_to_cg(coin: str) -> str:
    """Hyperliquid lists some low-priced assets as k-prefixed 1000x units (kPEPE, kBONK)."""
    if coin.startswith("k") and len(coin) > 1 and coin[1:].isupper():
        return coin[1:]
    return coin


def build_universe(top_n: int = 100) -> dict[str, int]:
    ranks = fetch_market_cap_ranks()
    perps = get_perp_universe()

    universe: dict[str, int] = {}
    for coin in perps:
        cg_sym = hl_symbol_to_cg(coin)
        rank = ranks.get(cg_sym)
        if rank is not None:
            universe[coin] = rank

    # keep the best-ranked top_n that are actually tradeable here
    ordered = sorted(universe.items(), key=lambda kv: kv[1])[:top_n]
    return dict(ordered)


def cache_coin(coin: str, days: int = DAYS) -> str:
    path = os.path.join(CACHE_DIR, f"{coin}.pkl")
    if os.path.exists(path):
        return "cached"

    now = int(time.time() * 1000)
    start = now - days * 86_400_000

    candles = get_candles_chunked(coin, "1d", start, now)
    if len(candles) < 200:
        return f"skip ({len(candles)} candles)"

    # Keep only the numeric fields. Hyperliquid also returns 's' (symbol) and
    # 'i' (interval) as strings; those are what poisoned the old cache format.
    blob = {
        "coin": coin,
        "candles": {
            "t": [int(c["t"]) for c in candles],
            "open": [float(c["o"]) for c in candles],
            "high": [float(c["h"]) for c in candles],
            "low": [float(c["l"]) for c in candles],
            "close": [float(c["c"]) for c in candles],
            "volume": [float(c["v"]) for c in candles],
        },
    }

    funding = get_funding_history(coin, start, now)
    blob["funding"] = {
        "t": [int(f["time"]) for f in funding],
        "rate": [float(f["fundingRate"]) for f in funding],
    }

    with open(path, "wb") as fh:
        pickle.dump(blob, fh)
    return f"ok ({len(candles)} candles, {len(funding)} funding)"


def main():
    os.makedirs(CACHE_DIR, exist_ok=True)

    if os.path.exists(RANKS_PATH):
        with open(RANKS_PATH) as fh:
            universe = json.load(fh)
        print(f"Reusing cached universe: {len(universe)} coins")
    else:
        universe = build_universe()
        with open(RANKS_PATH, "w") as fh:
            json.dump(universe, fh, indent=2)
        print(f"Built universe: {len(universe)} tradeable top-100 coins")

    if not os.path.exists(LEVERAGE_PATH):
        levs = get_max_leverage()
        with open(LEVERAGE_PATH, "w") as fh:
            json.dump(levs, fh, indent=2, sort_keys=True)
        print(f"Max-leverage table: {len(levs)} markets -> {LEVERAGE_PATH}")

    for i, coin in enumerate(sorted(universe, key=lambda c: universe[c]), 1):
        status = cache_coin(coin)
        print(f"[{i}/{len(universe)}] rank {universe[coin]:>3} {coin}: {status}", flush=True)

    print("\nCache complete.")


if __name__ == "__main__":
    main()
