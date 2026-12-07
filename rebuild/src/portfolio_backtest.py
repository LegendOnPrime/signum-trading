"""Portfolio backtest of TR-GC-Crypto-LS-7, implemented to the routine spec.

This replaces the earlier single-asset backtest.py, which tested each coin in
isolation and got the SHORT side wrong (it used the lower GC band; the real
strategy never references the lower band at all -- shorts key off gc.filter).

Implemented per the spec, in the spec's own order of operations:
  Step 3  BTC regime      -- BTC downtrend := BTC close < its gc.filter
  Step 4  force-trim      -- >2 longs/shorts: close worst by unrealized PnL% first
  Step 5  long exits      -- close < upper band, or drifted out of the radar
  Step 6  short exits     -- close > gc.filter (STOP), close <= 0.65*entry (TP), or drift-out
  Step 7  long entries    -- close crossed ABOVE upper band; cap 2; priority: recent breakout, then rank
  Step 8  short entries   -- HEDGE: Red trend + cross down through filter
                             BEAR:  BTC downtrend + Red trend + high >= 0.98*filter + close < filter
                             cap 2; hedge prioritised over bear, then rank

SIZING (corrected 2026-08-05 against the real bot's order log): leverage is
per-asset, not flat. Hyperliquid caps each market separately and the live fills
show 3x (CAKE, SKY, AERO, BSV), 5x and 6x. Each position therefore uses
min(TARGET_LEVERAGE, that market's max), which also moves the liquidation
price to the correct distance -- flat 6x put it at a 16.7% adverse move for
assets that in reality sat at 3x (33%), inflating the liquidation count.

INFERENCES (spec does not define these; Signum's API supplied them):
  - gc.trend colour: derived as Green when the filter is rising, Red when
    falling, Grey when flat. Standard Gaussian Channel convention, but unverified.
  - breakoutDate: derived as the date of the most recent close-above-upper-band
    cross for that asset.
  - GC params poles=4 / period=144 / mult=1.414 remain unconfirmed guesses.

Also modelled: liquidation (intraday, vs each bar's high/low), taker fees both
sides, and real hourly funding accrual over each holding period.

The pass/fail test is the HOLDING-PERIOD DISTRIBUTION against the real bot's
logs, not the return number -- leverage and sizing both changed during the
only ground-truth window, so its P&L was produced by a config that no longer
exists and fitting to it would mean fitting a superseded config.
"""
import json
import os
import pickle

import pandas as pd

from gaussian_channel import gaussian_channel

TAKER_FEE = 0.00045
TARGET_LEVERAGE = 6       # what the routine asks for; the market cap may be lower
MARGIN_FRACTION = 0.20    # current config. Started at 6%, ramped to 20% after Jul 21.
MIN_NOTIONAL = 10.0
SHORT_TP_MULT = 0.65      # spec: exit when close <= 0.65 x entry (~35% in favour)
BEAR_TOUCH = 0.98         # spec: high >= 0.98 x filter counts as reaching the filter
MAX_LONGS = 2
MAX_SHORTS = 2

DATA_DIR = os.path.join(os.path.dirname(__file__), "..", "data")
CACHE_DIR = os.path.join(DATA_DIR, "cache_v2")


def load_universe() -> dict[str, int]:
    with open(os.path.join(DATA_DIR, "universe_ranks.json")) as fh:
        return json.load(fh)


def load_max_leverage() -> dict[str, int]:
    path = os.path.join(DATA_DIR, "max_leverage.json")
    if not os.path.exists(path):
        return {}
    with open(path) as fh:
        return json.load(fh)


def load_assets(universe: dict[str, int], max_lev: dict[str, int]) -> dict[str, dict]:
    """coin -> {'df': indicators DataFrame, 'funding': Series, 'rank': int, 'lev': int}"""
    assets = {}
    for coin, rank in universe.items():
        path = os.path.join(CACHE_DIR, f"{coin}.pkl")
        if not os.path.exists(path):
            continue
        with open(path, "rb") as fh:
            blob = pickle.load(fh)

        # cache holds primitives (see cache_data.py); rebuild the frames here
        c = blob["candles"]
        candles = pd.DataFrame(
            {k: c[k] for k in ("open", "high", "low", "close", "volume")},
            index=pd.to_datetime(c["t"], unit="ms"),
        )
        f = blob["funding"]
        funding = pd.Series(f["rate"], index=pd.to_datetime(f["t"], unit="ms")).sort_index()

        df = gaussian_channel(candles)

        # gc.trend colour (INFERRED: filter direction)
        slope = df["gc_filter"].diff()
        df["gc_trend"] = "Grey"
        df.loc[slope > 0, "gc_trend"] = "Green"
        df.loc[slope < 0, "gc_trend"] = "Red"

        # breakoutDate (INFERRED: last close-above-upper cross, forward-filled)
        crossed_up = (df["close"] > df["gc_upper"]) & (
            df["close"].shift(1) <= df["gc_upper"].shift(1)
        )
        breakout = pd.Series(pd.NaT, index=df.index)
        breakout[crossed_up] = df.index[crossed_up]
        df["breakout_date"] = breakout.ffill()

        assets[coin] = {
            "df": df,
            "funding": funding,
            "rank": rank,
            # unknown markets fall back to the target rather than silently
            # assuming a cap we have not verified
            "lev": min(TARGET_LEVERAGE, max_lev.get(coin, TARGET_LEVERAGE)),
        }
    return assets


def funding_sum(fs: pd.Series, start, end) -> float:
    if fs.empty:
        return 0.0
    return float(fs[(fs.index > start) & (fs.index <= end)].sum())


class Portfolio:
    def __init__(self, start_nav: float, margin_fraction: float = MARGIN_FRACTION):
        self.realized = start_nav          # equity excluding open unrealized PnL
        self.margin_fraction = margin_fraction
        self.positions: dict[str, dict] = {}
        self.trades: list[dict] = []
        self.skipped_min_notional = 0
        self.skipped_cap = 0

    def unrealized(self, marks: dict[str, float]) -> float:
        total = 0.0
        for coin, p in self.positions.items():
            px = marks.get(coin)
            if px is None:
                continue
            move = (px - p["entry_price"]) / p["entry_price"]
            total += (move if p["side"] == "long" else -move) * p["notional"]
        return total

    def nav(self, marks: dict[str, float]) -> float:
        return self.realized + self.unrealized(marks)

    def pnl_pct(self, coin: str, price: float) -> float:
        """Unrealized PnL as % of margin -- the spec's force-trim ranking key."""
        p = self.positions[coin]
        move = (price - p["entry_price"]) / p["entry_price"]
        signed = move if p["side"] == "long" else -move
        return signed * p["leverage"] * 100

    def open(self, coin: str, side: str, price: float, t, nav: float, lev: int) -> bool:
        margin = nav * self.margin_fraction
        notional = margin * lev
        if notional < MIN_NOTIONAL:
            self.skipped_min_notional += 1
            return False
        fee = notional * TAKER_FEE
        self.realized -= fee
        liq = price * (1 - 1 / lev) if side == "long" else price * (1 + 1 / lev)
        self.positions[coin] = {
            "side": side, "entry_price": price, "entry_time": t, "leverage": lev,
            "margin": margin, "notional": notional, "entry_fee": fee, "liq_price": liq,
        }
        self.trades.append({"date": t, "coin": coin, "action": "ENTER", "side": side,
                            "price": price, "notional": round(notional, 2), "leverage": lev,
                            "pnl": "", "days_held": "", "reason": ""})
        return True

    def close(self, coin: str, price: float, t, reason: str, funding: pd.Series):
        p = self.positions.pop(coin)
        move = (price - p["entry_price"]) / p["entry_price"]
        signed = move if p["side"] == "long" else -move
        price_pnl = signed * p["notional"]

        accrued = funding_sum(funding, p["entry_time"], t)
        funding_cost = accrued * p["notional"] * (1 if p["side"] == "long" else -1)

        exit_fee = p["notional"] * TAKER_FEE
        pnl = price_pnl - p["entry_fee"] - exit_fee - funding_cost
        self.realized += pnl
        days = (t - p["entry_time"]).days
        self.trades.append({"date": t, "coin": coin, "action": "EXIT", "side": p["side"],
                            "price": price, "notional": round(p["notional"], 2),
                            "leverage": p["leverage"], "pnl": round(pnl, 2),
                            "days_held": days, "reason": reason})

    def held(self, side: str) -> list[str]:
        return [c for c, p in self.positions.items() if p["side"] == side]


def holding_period_stats(closed: list[dict]) -> dict:
    """Distribution of days-held, split by side.

    This is the metric the rebuild is judged on: the real bot's long side
    turns over fast (a long exits as soon as close slips under the OUTER
    upper band) while shorts persist (a short only exits when close climbs
    back over the CENTRELINE filter, which is much further away).
    """
    out = {}
    for side in ("long", "short", "all"):
        rows = [tr for tr in closed if side == "all" or tr["side"] == side]
        days = sorted(tr["days_held"] for tr in rows)
        if not days:
            out[side] = None
            continue
        buckets = {"1d": 0, "2-3d": 0, "4-7d": 0, "8-14d": 0, "15d+": 0}
        for d in days:
            if d <= 1:
                buckets["1d"] += 1
            elif d <= 3:
                buckets["2-3d"] += 1
            elif d <= 7:
                buckets["4-7d"] += 1
            elif d <= 14:
                buckets["8-14d"] += 1
            else:
                buckets["15d+"] += 1
        out[side] = {
            "n": len(days),
            "median": days[len(days) // 2],
            "mean": round(sum(days) / len(days), 1),
            "max": days[-1],
            "buckets": buckets,
        }
    return out


def run(assets: dict[str, dict], start_nav: float = 1000.0,
        start_date=None, end_date=None, margin_fraction: float = MARGIN_FRACTION) -> dict:
    # union of all dates, ascending. Indicators are always computed on full
    # history; start/end only restrict which days are TRADED, so a short
    # validation window still sees a warmed-up 144-period filter.
    all_dates = sorted({d for a in assets.values() for d in a["df"].index})
    if start_date is not None:
        all_dates = [d for d in all_dates if d >= pd.Timestamp(start_date)]
    if end_date is not None:
        all_dates = [d for d in all_dates if d <= pd.Timestamp(end_date)]
    pf = Portfolio(start_nav, margin_fraction)
    equity_curve = []

    for t in all_dates:
        # --- snapshot today's radar (assets with a bar today) ---
        radar = {}
        for coin, a in assets.items():
            df = a["df"]
            if t not in df.index:
                continue
            i = df.index.get_loc(t)
            if i == 0:
                continue
            row, prev = df.iloc[i], df.iloc[i - 1]
            radar[coin] = {
                "close": row["close"], "high": row["high"], "low": row["low"],
                "prev_close": prev["close"],
                "upper": row["gc_upper"], "prev_upper": prev["gc_upper"],
                "filter": row["gc_filter"], "prev_filter": prev["gc_filter"],
                "trend": row["gc_trend"], "breakout": row["breakout_date"],
                "rank": a["rank"], "lev": a["lev"],
            }
        if not radar:
            continue

        marks = {c: r["close"] for c, r in radar.items()}

        # --- liquidation sweep (intraday, before any signal logic) ---
        for coin in list(pf.positions):
            p = pf.positions[coin]
            r = radar.get(coin)
            if not r:
                continue
            if p["side"] == "long" and r["low"] <= p["liq_price"]:
                pf.close(coin, p["liq_price"], t, "LIQUIDATED", assets[coin]["funding"])
            elif p["side"] == "short" and r["high"] >= p["liq_price"]:
                pf.close(coin, p["liq_price"], t, "LIQUIDATED", assets[coin]["funding"])

        # --- Step 3: BTC regime ---
        btc = radar.get("BTC")
        btc_downtrend = bool(btc and btc["close"] < btc["filter"])

        # --- Step 4: force-trim pre-existing overage ---
        for side, cap in (("long", MAX_LONGS), ("short", MAX_SHORTS)):
            held = [c for c in pf.held(side) if c in marks]
            if len(held) > cap:
                ranked = sorted(held, key=lambda c: pf.pnl_pct(c, marks[c]), reverse=True)
                for coin in ranked[cap:]:
                    pf.close(coin, marks[coin], t, "force-trim overage", assets[coin]["funding"])

        exited_this_run: set[str] = set()

        # --- Step 5: long exits ---
        for coin in pf.held("long"):
            r = radar.get(coin)
            if r is None:                                  # drifted out of the radar
                px = assets[coin]["df"]["close"].asof(t)
                if pd.notna(px):
                    pf.close(coin, float(px), t, "drifted out of radar", assets[coin]["funding"])
                    exited_this_run.add(coin)
            elif r["close"] < r["upper"]:
                pf.close(coin, r["close"], t, "close < upper band", assets[coin]["funding"])
                exited_this_run.add(coin)

        # --- Step 6: short exits ---
        for coin in pf.held("short"):
            r = radar.get(coin)
            if r is None:
                px = assets[coin]["df"]["close"].asof(t)
                if pd.notna(px):
                    pf.close(coin, float(px), t, "drifted out of radar", assets[coin]["funding"])
                    exited_this_run.add(coin)
                continue
            entry = pf.positions[coin]["entry_price"]
            if r["close"] > r["filter"]:
                pf.close(coin, r["close"], t, "STOP: close > filter", assets[coin]["funding"])
                exited_this_run.add(coin)
            elif r["close"] <= SHORT_TP_MULT * entry:
                pf.close(coin, r["close"], t, "TAKE PROFIT 35%", assets[coin]["funding"])
                exited_this_run.add(coin)

        nav_now = pf.nav(marks)

        # --- Step 7: long entries ---
        slots = MAX_LONGS - len(pf.held("long"))
        if slots > 0:
            cands = [
                (c, r) for c, r in radar.items()
                if c not in pf.positions and c not in exited_this_run
                and r["close"] > r["upper"] and r["prev_close"] <= r["prev_upper"]
            ]
            # priority: most recent breakoutDate, then lowest market rank
            cands.sort(key=lambda cr: (
                -(cr[1]["breakout"].value if pd.notna(cr[1]["breakout"]) else 0),
                cr[1]["rank"],
            ))
            pf.skipped_cap += max(0, len(cands) - slots)
            for coin, r in cands[:slots]:
                pf.open(coin, "long", r["close"], t, nav_now, r["lev"])

        # --- Step 8: short entries ---
        slots = MAX_SHORTS - len(pf.held("short"))
        if slots > 0:
            hedge, bear = [], []
            for c, r in radar.items():
                if c in pf.positions or c in exited_this_run:
                    continue
                if r["trend"] != "Red":
                    continue
                if r["close"] < r["filter"] and r["prev_close"] >= r["prev_filter"]:
                    hedge.append((c, r))
                elif btc_downtrend and r["high"] >= BEAR_TOUCH * r["filter"] and r["close"] < r["filter"]:
                    bear.append((c, r))
            hedge.sort(key=lambda cr: cr[1]["rank"])
            bear.sort(key=lambda cr: cr[1]["rank"])
            cands = hedge + bear                          # hedge prioritised over bear
            pf.skipped_cap += max(0, len(cands) - slots)
            for coin, r in cands[:slots]:
                pf.open(coin, "short", r["close"], t, nav_now, r["lev"])

        equity_curve.append((t, pf.nav(marks)))

    eq = pd.Series(dict(equity_curve))
    dd = (eq - eq.cummax()) / eq.cummax()

    closed = [tr for tr in pf.trades if tr["action"] == "EXIT"]
    wins = [tr for tr in closed if tr["pnl"] > 0]
    losses = [tr for tr in closed if tr["pnl"] <= 0]
    gross_w = sum(tr["pnl"] for tr in wins)
    gross_l = -sum(tr["pnl"] for tr in losses)

    return {
        "start_nav": start_nav,
        "end_nav": eq.iloc[-1] if len(eq) else start_nav,
        "net_return_pct": (eq.iloc[-1] - start_nav) / start_nav * 100 if len(eq) else 0.0,
        "max_drawdown_pct": dd.min() * 100 if len(dd) else 0.0,
        "closed_trades": len(closed),
        "win_rate_pct": len(wins) / len(closed) * 100 if closed else 0.0,
        "profit_factor": (gross_w / gross_l) if gross_l > 0 else float("inf"),
        "liquidations": sum(1 for tr in closed if tr["reason"] == "LIQUIDATED"),
        "force_trims": sum(1 for tr in closed if tr["reason"] == "force-trim overage"),
        "skipped_min_notional": pf.skipped_min_notional,
        "skipped_cap": pf.skipped_cap,
        "holding": holding_period_stats(closed),
        "trades": pf.trades,
        "equity": eq,
    }


def print_report(label: str, res: dict) -> None:
    print(f"=== {label} ===")
    print(f"  End NAV:             ${res['end_nav']:.2f}")
    print(f"  Net return:          {res['net_return_pct']:.2f}%")
    print(f"  Max drawdown:        {res['max_drawdown_pct']:.2f}%")
    print(f"  Closed trades:       {res['closed_trades']}")
    print(f"  Win rate:            {res['win_rate_pct']:.1f}%")
    print(f"  Profit factor:       {res['profit_factor']:.3f}")
    print(f"  Liquidations:        {res['liquidations']}")
    print(f"  Force-trims:         {res['force_trims']}")
    print(f"  Skipped (<$10 min):  {res['skipped_min_notional']}")
    print(f"  Skipped (cap full):  {res['skipped_cap']}")
    for side in ("long", "short", "all"):
        h = res["holding"][side]
        if not h:
            continue
        b = " ".join(f"{k}={v}" for k, v in h["buckets"].items())
        print(f"  Held {side:<5} n={h['n']:<4} median={h['median']}d "
              f"mean={h['mean']}d max={h['max']}d   {b}")
    print()


if __name__ == "__main__":
    universe = load_universe()
    max_lev = load_max_leverage()
    assets = load_assets(universe, max_lev)
    print(f"Loaded {len(assets)} of {len(universe)} universe coins from cache.")
    if not max_lev:
        print("WARNING: data/max_leverage.json missing -- every asset fell back to "
              f"flat {TARGET_LEVERAGE}x, which is the bug this run is meant to fix.")
    else:
        capped = {c: a["lev"] for c, a in assets.items() if a["lev"] < TARGET_LEVERAGE}
        print(f"Leverage: {len(assets) - len(capped)} assets at {TARGET_LEVERAGE}x, "
              f"{len(capped)} capped lower by the exchange, e.g. "
              f"{dict(sorted(capped.items(), key=lambda kv: kv[1])[:6])}")
    print()

    for label, nav0 in (("$95 (Signum's real account)", 95.0), ("$1000", 1000.0)):
        res = run(assets, start_nav=nav0)
        print_report(f"Start NAV {label}", res)

    pd.DataFrame(res["trades"]).to_csv(os.path.join(DATA_DIR, "portfolio_trades.csv"), index=False)
    print("Trade log -> data/portfolio_trades.csv")
