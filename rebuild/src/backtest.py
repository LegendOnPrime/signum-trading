"""Phase 0 backtest: BTC-only Gaussian Channel long/short perp strategy on Hyperliquid.

Scope decision (2026-08-04): BTC only first, to prove the full trade
loop (entries/exits, leverage, $10 min notional, fees, funding) before
expanding to a multi-asset universe. Not a byte-for-byte Signum replica —
The project notes document Signum's LONG exit rule
("close below the upper GC band") and rough short logic, but never its exact
long-entry rule or precise short mechanics. This uses the standard/vanilla
Gaussian Channel breakout as the best-documented public baseline:

  Long entry:  close crosses above gc_upper
  Long exit:   close closes back below gc_upper          (per the project notes)
  Short entry: close crosses below gc_lower
  Short exit:  close closes back above gc_lower, OR +35% take-profit (per the project notes)

Single position at a time (long, short, or flat) — the 2-long/2-short cap
and hedge logic only matter once multiple assets are in play.
"""
import time

import numpy as np
import pandas as pd

from gaussian_channel import gaussian_channel
from hyperliquid_data import get_candles_chunked, get_funding_history

TAKER_FEE = 0.00045       # ~0.045%, matches the closing-cost note in the project notes
LEVERAGE = 6
MARGIN_FRACTION = 0.20    # of current NAV, per Signum's actual (bug-fixed) sizing
MIN_NOTIONAL = 10.0       # Hyperliquid's enforced minimum order size
SHORT_TAKE_PROFIT = 0.35  # ~35% per the project notes


def load_coin(coin: str, days: int = 730) -> tuple[pd.DataFrame, pd.Series]:
    now = int(time.time() * 1000)
    start = now - days * 86_400_000

    candles = get_candles_chunked(coin, "1d", start, now)
    df = pd.DataFrame(candles)
    df["t"] = pd.to_datetime(df["t"], unit="ms")
    df = df.set_index("t")
    for col in ("o", "h", "l", "c", "v"):
        df[col] = df[col].astype(float)
    df = df.rename(columns={"o": "open", "h": "high", "l": "low", "c": "close", "v": "volume"})

    funding = get_funding_history(coin, start, now)
    fs = pd.Series(
        {pd.to_datetime(f["time"], unit="ms"): float(f["fundingRate"]) for f in funding}
    ).sort_index()
    return df, fs


def hourly_funding_sum(fs: pd.Series, start, end) -> float:
    """Sum of hourly funding rates in (start, end] — the accrual while a position was open."""
    window = fs[(fs.index > start) & (fs.index <= end)]
    return window.sum()


def run_backtest(df: pd.DataFrame, fs: pd.Series, start_nav: float) -> dict:
    gc = gaussian_channel(df)

    nav = start_nav
    equity_curve = []  # (time, mark_to_market_nav)
    trades = []
    skipped_min_notional = 0

    position = None  # dict: side, entry_price, entry_time, notional, qty

    times = gc.index
    for i in range(1, len(gc)):
        t = times[i]
        prev_close = gc["close"].iloc[i - 1]
        close = gc["close"].iloc[i]
        prev_upper = gc["gc_upper"].iloc[i - 1]
        upper = gc["gc_upper"].iloc[i]
        prev_lower = gc["gc_lower"].iloc[i - 1]
        lower = gc["gc_lower"].iloc[i]

        # --- manage open position: check liquidation first (intraday), then strategy exit ---
        if position is not None:
            side = position["side"]
            exit_now = False
            reason = None
            exit_price = close

            day_high = gc["high"].iloc[i]
            day_low = gc["low"].iloc[i]
            if side == "long" and day_low <= position["liq_price"]:
                exit_now, reason, exit_price = True, "LIQUIDATED", position["liq_price"]
            elif side == "short" and day_high >= position["liq_price"]:
                exit_now, reason, exit_price = True, "LIQUIDATED", position["liq_price"]
            elif side == "long" and close < upper:
                exit_now, reason = True, "close < upper band"
            elif side == "short":
                unrealized = (position["entry_price"] - close) / position["entry_price"]
                if close > lower:
                    exit_now, reason = True, "close > lower band"
                elif unrealized >= SHORT_TAKE_PROFIT:
                    exit_now, reason = True, "35% take-profit"

            if exit_now:
                notional = position["notional"]
                if side == "long":
                    price_pnl = (exit_price - position["entry_price"]) / position["entry_price"] * notional
                else:
                    price_pnl = (position["entry_price"] - exit_price) / position["entry_price"] * notional

                funding_accrued = hourly_funding_sum(fs, position["entry_time"], t)
                funding_cost = funding_accrued * notional if side == "long" else -funding_accrued * notional

                exit_fee = notional * TAKER_FEE
                pnl = price_pnl - position["entry_fee"] - exit_fee - funding_cost

                nav += pnl
                trades.append({
                    "side": side, "entry_time": position["entry_time"], "exit_time": t,
                    "entry_price": position["entry_price"], "exit_price": exit_price,
                    "notional": notional, "pnl": pnl, "reason": reason,
                })
                position = None

        # --- look for new entry only if flat ---
        if position is None:
            entered = None
            if prev_close <= prev_upper and close > upper:
                entered = "long"
            elif prev_close >= prev_lower and close < lower:
                entered = "short"

            if entered:
                margin = nav * MARGIN_FRACTION
                notional = margin * LEVERAGE
                if notional < MIN_NOTIONAL:
                    skipped_min_notional += 1
                else:
                    entry_fee = notional * TAKER_FEE
                    # Liquidation price: adverse move of 1/leverage wipes the margin.
                    # Simplification — ignores maintenance-margin buffer, so this is
                    # slightly optimistic (real liquidation triggers a touch earlier).
                    if entered == "long":
                        liq_price = close * (1 - 1 / LEVERAGE)
                    else:
                        liq_price = close * (1 + 1 / LEVERAGE)
                    position = {
                        "side": entered, "entry_price": close, "entry_time": t,
                        "notional": notional, "entry_fee": entry_fee, "liq_price": liq_price,
                    }
                    nav -= entry_fee

        # --- mark-to-market equity for drawdown tracking ---
        mtm = nav
        if position is not None:
            side = position["side"]
            notional = position["notional"]
            if side == "long":
                mtm += (close - position["entry_price"]) / position["entry_price"] * notional
            else:
                mtm += (position["entry_price"] - close) / position["entry_price"] * notional
        equity_curve.append((t, mtm))

    eq = pd.Series({t: v for t, v in equity_curve})
    running_max = eq.cummax()
    drawdown = (eq - running_max) / running_max
    max_dd = drawdown.min()

    wins = [tr for tr in trades if tr["pnl"] > 0]
    losses = [tr for tr in trades if tr["pnl"] <= 0]
    gross_win = sum(tr["pnl"] for tr in wins)
    gross_loss = -sum(tr["pnl"] for tr in losses)
    profit_factor = (gross_win / gross_loss) if gross_loss > 0 else float("inf")

    return {
        "start_nav": start_nav,
        "end_nav": nav,
        "net_return_pct": (nav - start_nav) / start_nav * 100,
        "max_drawdown_pct": max_dd * 100,
        "num_trades": len(trades),
        "win_rate_pct": (len(wins) / len(trades) * 100) if trades else 0.0,
        "profit_factor": profit_factor,
        "skipped_min_notional": skipped_min_notional,
        "trades": trades,
        "equity_curve": eq,
    }


if __name__ == "__main__":
    # Out-of-sample check: identical strategy code, unchanged, applied to ETH.
    # Same discipline as an earlier pullback-strategy test — an edge that only shows up
    # on BTC's specific 2-year price path is curve-fit, not real.
    for coin in ("BTC", "ETH"):
        df, fs = load_coin(coin, days=730)
        print(f"=== {coin}: {len(df)} daily candles, {len(fs)} hourly funding rows ===")

        result = run_backtest(df, fs, start_nav=1000.0)
        print(f"  End NAV:            ${result['end_nav']:.2f}")
        print(f"  Net return:         {result['net_return_pct']:.2f}%")
        print(f"  Max drawdown:       {result['max_drawdown_pct']:.2f}%")
        print(f"  Trades:             {result['num_trades']}")
        print(f"  Win rate:           {result['win_rate_pct']:.1f}%")
        print(f"  Profit factor:      {result['profit_factor']:.3f}")
        print(f"  Skipped (<$10 min): {result['skipped_min_notional']}")
        print()
