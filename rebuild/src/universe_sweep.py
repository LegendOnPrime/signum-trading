"""Sweep the entire Hyperliquid perp universe with the same (unchanged) single-asset
strategy from backtest.py, run independently per coin — not a portfolio backtest.

Purpose: find out whether the BTC/ETH edge is Hyperliquid-wide or just a
two-asset fluke, before building the real multi-asset engine (2-long/2-short
caps, force-trim). Uses a 1-year window (not 2) to control request volume
across 177 markets; anything that looks good here gets a full 2-year
confirmation run afterward via backtest.py.

Writes incrementally to data/universe_sweep.csv so a partial run is still useful.
"""
import csv
import os
import sys
import time

import pandas as pd

from backtest import run_backtest
from hyperliquid_data import get_perp_universe, get_candles_chunked, get_funding_history

MIN_CANDLES = 200  # need enough bars for the period=144 filter to mean anything
DAYS = 365
OUT_PATH = os.path.join(os.path.dirname(__file__), "..", "data", "universe_sweep.csv")

FIELDS = ["coin", "candles", "net_return_pct", "max_drawdown_pct", "num_trades",
          "win_rate_pct", "profit_factor", "skipped_min_notional", "error"]


def load_coin_safe(coin: str, days: int):
    now = int(time.time() * 1000)
    start = now - days * 86_400_000

    candles = get_candles_chunked(coin, "1d", start, now)
    if len(candles) < MIN_CANDLES:
        return None, None, f"only {len(candles)} candles (<{MIN_CANDLES})"

    df = pd.DataFrame(candles)
    df["t"] = pd.to_datetime(df["t"], unit="ms")
    df = df.set_index("t")
    for col in ("o", "h", "l", "c", "v"):
        df[col] = df[col].astype(float)
    df = df.rename(columns={"o": "open", "h": "high", "l": "low", "c": "close", "v": "volume"})

    funding = get_funding_history(coin, start, now)
    fs = pd.Series({pd.to_datetime(f["time"], unit="ms"): float(f["fundingRate"]) for f in funding}).sort_index()
    return df, fs, None


def main():
    universe = get_perp_universe()
    print(f"Sweeping {len(universe)} Hyperliquid perp markets, {DAYS}-day window each.\n")

    os.makedirs(os.path.dirname(OUT_PATH), exist_ok=True)
    write_header = not os.path.exists(OUT_PATH)

    with open(OUT_PATH, "a", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDS)
        if write_header:
            writer.writeheader()

        for i, coin in enumerate(universe, 1):
            row = {"coin": coin}
            try:
                df, fs, err = load_coin_safe(coin, DAYS)
                if err:
                    row.update({"candles": 0, "error": err})
                else:
                    result = run_backtest(df, fs, start_nav=1000.0)
                    row.update({
                        "candles": len(df),
                        "net_return_pct": round(result["net_return_pct"], 2),
                        "max_drawdown_pct": round(result["max_drawdown_pct"], 2),
                        "num_trades": result["num_trades"],
                        "win_rate_pct": round(result["win_rate_pct"], 1),
                        "profit_factor": round(result["profit_factor"], 3) if result["profit_factor"] != float("inf") else "inf",
                        "skipped_min_notional": result["skipped_min_notional"],
                        "error": "",
                    })
            except Exception as e:
                row.update({"candles": 0, "error": str(e)[:200]})

            writer.writerow(row)
            f.flush()
            print(f"[{i}/{len(universe)}] {coin}: {row.get('net_return_pct', 'SKIP')} "
                  f"{'(' + row['error'] + ')' if row.get('error') else ''}")

    print(f"\nDone. Results in {OUT_PATH}")


if __name__ == "__main__":
    main()
