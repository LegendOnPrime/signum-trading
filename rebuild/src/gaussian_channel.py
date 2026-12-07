"""Gaussian Channel indicator (Ehlers-style N-pole low-pass filter + ATR bands).

Reimplementation of the "Gaussian Channel [DW]" TradingView indicator that
Signum's Trend Radar was built on. Signum never published its exact
poles/period/multiplier — wiki/projects/signum-trading-routines.md flags
"likely poles=4, period=144, mult=1.414" as unconfirmed; treat these as a
starting point to validate against, not ground truth.

Filter mechanism: an N-pole filter is mathematically a 1-pole EMA-style
filter cascaded N times in series, with the per-pole alpha frequency-warped
by pow(1.414, 2/N) so the -3dB cutoff stays pinned to `period` regardless of
pole count (this is the standard Ehlers cascade construction).
"""
import math

import numpy as np
import pandas as pd


def _one_pole_alpha(period: int, poles: int) -> float:
    beta = (1 - math.cos(2 * math.pi / period)) / (math.pow(1.414, 2.0 / poles) - 1)
    alpha = -beta + math.sqrt(beta * beta + 2 * beta)
    return alpha


def _cascade_filter(source: pd.Series, alpha: float, poles: int) -> pd.Series:
    """N-pole filter = a 1-pole IIR applied N times in series.

    pandas' ewm(adjust=False) is exactly that recurrence
    (y[0]=x[0]; y[i]=alpha*x[i]+(1-alpha)*y[i-1]) but runs in C, which matters
    when sweeping parameters across ~100 assets.
    """
    stage = source.astype(float)
    for _ in range(poles):
        stage = stage.ewm(alpha=alpha, adjust=False).mean()
    return stage


def gaussian_channel(df: pd.DataFrame, period: int = 144, poles: int = 4, mult: float = 1.414,
                      source_col: str = "close") -> pd.DataFrame:
    """df must have columns: high, low, close (indexed by time, ascending).

    Returns df with added columns: gc_filter, gc_upper, gc_lower (True Range filtered the same way).
    """
    alpha = _one_pole_alpha(period, poles)

    filt = _cascade_filter(df[source_col], alpha, poles)

    prev_close = df["close"].shift(1)
    tr = pd.concat([
        df["high"] - df["low"],
        (df["high"] - prev_close).abs(),
        (df["low"] - prev_close).abs(),
    ], axis=1).max(axis=1)
    tr.iloc[0] = df["high"].iloc[0] - df["low"].iloc[0]

    filtered_tr = _cascade_filter(tr, alpha, poles)

    out = df.copy()
    out["gc_filter"] = filt
    out["gc_upper"] = filt + mult * filtered_tr
    out["gc_lower"] = filt - mult * filtered_tr
    return out


if __name__ == "__main__":
    import time
    from hyperliquid_data import get_candles_chunked

    now = int(time.time() * 1000)
    two_years_ms = 2 * 365 * 86_400_000
    candles = get_candles_chunked("BTC", "1d", now - two_years_ms, now)

    df = pd.DataFrame(candles)
    df["t"] = pd.to_datetime(df["t"], unit="ms")
    df = df.set_index("t")
    for col in ("o", "h", "l", "c", "v"):
        df[col] = df[col].astype(float)
    df = df.rename(columns={"o": "open", "h": "high", "l": "low", "c": "close", "v": "volume"})

    gc = gaussian_channel(df)
    print(gc[["close", "gc_filter", "gc_upper", "gc_lower"]].tail(10))

    trend_up = gc["gc_filter"].diff() > 0
    print(f"\nBars in uptrend (filter rising) over window: {trend_up.sum()} / {len(gc)}")
