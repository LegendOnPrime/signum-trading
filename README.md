# Signum Trading Routines + Self-Hosted Rebuild

A small, real-money experiment in LLM-driven crypto perp trading, and the backtest that showed why it should not be run again.

**Short version:** a Signum bot trading Hyperliquid perpetual futures, driven by two scheduled claude.ai cloud routines, ran with real money from 2026-07-06 to 2026-07-26. It went from **$97.21 to $94.23 (-3.1%)** and was shut down when the Signum trial expired. A self-hosted Python rebuild was then used to backtest the exact rules over 2 years. The conclusion was **no surviving edge**: at the best setting tested, almost all of the profit came from two trades out of 219. The project is **shelved**.

> **Not financial advice.** This repository documents a failed trading experiment. Nothing here is a recommendation to trade anything. Leveraged perpetual futures can lose your whole deposit fast. Do not run this code with money.

Sources for every number below are the author's private project notes (an Obsidian wiki page and two memory notes, last updated 2026-08-09) and the result files in `rebuild/data/`. Dates are when each fact was recorded. If a number is not recorded, this README says so instead of estimating it.

---

## 1. What it is

Two parts:

| Part | What | Where |
|---|---|---|
| (a) Original | A Signum-hosted bot (strategy "TR-GC-Crypto-LS-7") executing long/short perps on Hyperliquid, driven by two claude.ai cloud routines (scheduled LLM prompts) through Signum's MCP connector. | No code exists. It ran entirely in hosted services. Documented below. |
| (b) Rebuild | A from-scratch Python backtester for the same rules, using Hyperliquid's free public API. Phase 0 (backtesting) only. | [`rebuild/`](rebuild/) |

The original routine prompts were never saved as text, so they are **not** in this repo. Section 2 reconstructs the rules from the recorded spec.

## 2. How it worked (the original)

### Architecture

```
claude.ai cloud routine (cron)
  -> Signum MCP connector
      -> Signum signal router
          -> Hyperliquid perps (the account owner's wallet)
```

Signum held an **agent/API wallet** that could trade but **could not withdraw**, which was the one good security property of the setup.

### Routine schedule

| Routine | Cron (UTC) | Role |
|---|---|---|
| Nightly trader ("Claude Demo (SIGNUM -> Hyperliquid)", bot `<BOT_ID>`) | `30 0 * * *` (daily, 00:30 UTC) | Read the Trend Radar and **placed real trades** |
| "bot liquidation check" | `0 */4 * * *` | Read-only watchdog. Emailed if a position was below -40% (WATCH) or -60% (HIGH RISK) |

### Strategy: TR-GC-Crypto-LS-7

A daily **Gaussian Channel** (GC) "Trend Radar" over the top 100 coins by market rank, traded as long/short perps.

- **Caps:** 2 longs and 2 shorts, hard. Step 4 force-trims anything past the cap, worst unrealized PnL% first.
- **Long entry:** close crosses above the upper GC band. Priority goes to the most recent `breakoutDate`, then the lowest market rank.
- **Long exit:** close below the upper GC band, or the coin drops out of the radar.
- **Short entry, two types (HEDGE before BEAR):**
  - HEDGE: `gc.trend` is Red and the close crosses down through `gc.filter` (the centre line).
  - BEAR: BTC is below its own `gc.filter`, trend is Red, `high >= 0.98 x gc.filter`, and the close is below the filter (a rejected bounce).
- **Short exit:** close above `gc.filter` (stop), take-profit when `close <= 0.65 x entry` (about 35%), or drift-out.
- **The lower GC band is never used.**
- **Leverage:** target 6x. In practice, the bot's leverage was `min(6, exchange max)`. Fills at 3x, 5x and 6x match Hyperliquid's per-coin caps exactly (confirmed 2026-08-05 against Hyperliquid's `meta` endpoint).
- **Sizing:** margin = a percentage of NAV per entry, with `notional = margin x leverage`.

### How the risk parameters were chosen (honestly: not by testing)

The strategy launched as 12 signals at 1x leverage with tiered 8%/4%/2% sizing. **Every signal was skipped**, because Hyperliquid has a **~$10 minimum order notional** and the largest tier on a $97 account was only **$7.78**. The fix was to concentrate (12 positions became 2+2) and raise leverage (1x, then 3x, then 6x), and later raise sizing (6%, then 20%).

**Every risk parameter in this strategy exists to get past a $10 exchange minimum on a ~$95 account. None of it came from a backtest.** (Recorded 2026-07-26.)

The bot's order log (recovered 2026-08-05) shows sizing **ramped during the live window**: 6%, then 7-9%, then 10%, then 14-15.7%, and **20% only after Jul 21**.

A wording bug also surfaced. "SIZE every entry at 6% of NAV" was ambiguous, and the executing LLM read it as notional instead of margin. The prompt was changed to state `notional = margin x leverage`.

## 3. Actual live results

Live window: **2026-07-06 to 2026-07-26** (went live Jul 6; last successful fill Jul 21; wound down Jul 26).

| Metric | Value | Source / date |
|---|---|---|
| Starting capital | **$97.21** USDC (baseline, 2026-07-05) | wiki, 2026-07-26 |
| Ending balance (flat, all positions closed) | **$94.23** (verified `USDC 94.2282730`, `positions: []`) | wiki + memory, 2026-07-26 |
| Net P&L | **-$2.98 (-3.1%)** over ~3 weeks | wiki + memory, 2026-07-26 |
| Positions opened | **20** in 19 days | bot logs, recovered 2026-08-05 |
| Win rate / closed-trade count | **Not recorded** as a single figure | n/a |
| Closing costs at wind-down | ~$171 total notional x ~0.045% taker = **~$0.08** | wiki, 2026-07-26 |

The ~3-week figure includes about 5 days when the bot could not trade (see section 4).

**Where the P&L came from** (wiki, 2026-08-05). The four positions still open at wind-down closed net positive: UNI **+$4.47** (held 16 days), POL **+$2.74** (5 days), GRAM **+$4.32** (19 days), ETHFI **-$2.79** (10 days), a total of **+$8.74**. The other **16 shorter trades (1-7 days) lost about -$11.7**. Mean holding time for closed trades was **1.4 days for longs and 3.0 days for shorts**. Longs exit on the outer band, so they are structurally hair-triggered.

**Verdict at the time:** no demonstrated edge, on a sample too short to condemn it either.

## 4. Why it stopped

1. **The Signum trial ended (2026-07-26).** Order execution was gated (`skipped sell signal because no active or trial subscription was found`), but **reads still worked**. So the nightly routine's own "is the data OK?" check passed every night. It read the radar, submitted orders, and Signum silently dropped them. It ran blind for about 5 days before anyone noticed. **Exits were blocked too.** The routine could not close a losing ETHFI long.
2. **The owner closed all four positions manually** on Hyperliquid's web app on 2026-07-26.
3. **The owner chose not to pay a monthly subscription** and decided to rebuild the system self-hosted instead.
4. **The routines kept firing nightly signals into the void** until they were stopped on 2026-08-05: bot disabled, both routines disabled. Restoring a subscription before then would have resumed live trading with real money.
5. On 2026-08-09 the remaining ~$94.22 was withdrawn from Hyperliquid ($1 withdrawal fee) to move into a spot BTC/ETH hold.

**Lesson:** a subscription lapse does not fail loudly. Any automated trader must **verify fills**, not just that an order was submitted.

## 5. The rebuild (`rebuild/`)

### Goal

Replace Signum at about $0/month. Use `hyperliquid-python-sdk` for execution with a trade-only API wallet, compute the Gaussian Channel from Hyperliquid's free candle API, and schedule runs with GitHub Actions cron. Planned phases:

- **Phase 0:** backtest the exact rules with the $10 minimum, fees and funding enforced (no keys, no money).
- **Phase 1:** paper runner.
- **Phase 2:** small live execution.
- **Phase 3:** scheduling and a rebuilt watchdog.

**Only Phase 0 was built.** It failed the gate, so Phases 1-3 were never started.

### Files

| File | Purpose |
|---|---|
| `src/hyperliquid_data.py` | Public `/info` wrapper: perp universe, per-market max leverage, chunked candles, hourly funding (chunked to 18 days because the endpoint silently caps at 500 rows), 429 backoff. |
| `src/gaussian_channel.py` | From-scratch Ehlers-style N-pole Gaussian filter + ATR bands (defaults poles=4, period=144, mult=1.414). |
| `src/cache_data.py` | Builds the top-100 universe (CoinGecko ranks **as of today**, which biases results; see section 6) and caches candles/funding as plain lists in `data/cache_v2/`. |
| `src/portfolio_backtest.py` | The real Phase 0 engine. Portfolio-level, 2L+2S caps, force-trim, HEDGE/BEAR shorts, per-asset leverage, liquidation, taker fees, hourly funding, holding-period stats. |
| `src/backtest.py`, `src/universe_sweep.py` | **Superseded.** Early single-asset tests that used the wrong short rule (lower band). Kept for history only. |
| `data/max_leverage.json` | Hyperliquid per-market max leverage (177 markets), fetched 2026-08-05. |
| `data/universe_ranks.json` | The 100-coin universe used (ranks as fetched 2026-08-04). |
| `data/portfolio_trades.csv` | Trade log of the default run: 2024-08-07 to 2026-08-06, 20% margin, target 6x, $1,000 start, full (biased) universe. It contains 224 closed trades with closed-trade P&L summing to **-$574.15**, 50 winners (**22.3%**), and 10 liquidations. These are computed directly from the file. |
| `data/universe_sweep.csv` | Output of the superseded single-asset sweep. **Invalid** for judging this strategy (wrong short rule, coins tested in isolation). |

Market-data caches (~68 MB) are not included. To regenerate them: `pip install -r rebuild/requirements.txt`, then `cd rebuild/src && python cache_data.py && python portfolio_backtest.py`.

**Reproducibility caveat:** only the default config (20% margin, 6x target, full universe) runs directly from the committed code. The margin sweep uses the `margin_fraction` argument to `run()`. The leverage sweep and the "remove ZEC/SUI" tests were done by changing `TARGET_LEVERAGE` and filtering the universe by hand. **Those variants are not scripted in this repo.** Also, docstrings in the code still call the GC parameters and `gc.trend` "unconfirmed". They were confirmed later (see below), and the code comments were not updated.

### Phase 0 results (2-year window, daily candles; all recorded 2026-08-04 to 2026-08-06)

**Validation against the live window.** This passed for signal selection, not for P&L.

- **20 vs 20** position opens.
- **3 of 4** day-one entries matched, including direction. The 4th, GRAM, has too little history to be in the universe.
- PYTH notional was **$29.16 vs the real $29.17**.
- Long holding time was a mean of **1.6 d vs 1.4 d**.
- Window P&L did **not** match (**-14.4% vs -3.1%**). This is expected because sizing changed during the live window.

An earlier unfaithful version produced **-49.6%** for the same window, and **-96.6%** over 2 years. Those numbers describe a bug, not the strategy.

**Indicator check (2026-08-06).** Compared against Signum's own published radar values on 71 coins and 213 candle-days:

- poles=4/period=144 gave a **0.1745% median filter error**, against a ~0.06% baseline from the venues' prices differing.
- The implied multiplier was a median of **1.4212**.
- `gc.trend` agreed **213/213**.

**Sizing sweep.** Full universe, which is survivorship-biased. Same trades and same 10 liquidations at every setting; only the margin changes:

| Margin % of NAV | Return | Max DD | Profit factor |
|---|---|---|---|
| 3% | +38.3% | -29.0% | 1.205 |
| 6% (original live setting) | +51.8% | -48.8% | 1.125 |
| 10% | +37.1% | -68.9% | 1.057 |
| 15% | -12.7% | -85.5% | 0.998 |
| **20% (the final live setting)** | **-69.2%** | **-95.8%** | **0.951** |

**Survivorship correction.** The 25 coins too new to have existed 2 years ago were removed:

| Margin | Biased universe | Recent listings removed |
|---|---|---|
| 3% | +38.3%, PF 1.205 | **+17.5%, DD -28.7%, PF 1.098** |
| 6% | +51.8%, PF 1.125 | **+13.3%, DD -47.5%, PF 1.039** |
| 20% | -69.2%, PF 0.951 | -72.4%, PF 0.960 |

About **3/4 of the apparent edge was survivorship artifact.**

**Leverage sweep.** Honest universe, 6% margin:

| Target leverage | Liquidations | Return | Max DD | PF |
|---|---|---|---|---|
| 3x | 0 | +196.5% | -36.7% | 1.628 |
| 4x | 2 | +264.0% | -41.2% | 1.539 |
| 5x | 8 | +4.9% | -45.9% | 1.022 |
| 6x (live) | 9 | +13.3% | -47.5% | 1.039 |

**The test that killed it.** Remove the best performers from the universe and re-run at 3x / 6% margin:

| Universe | Return | PF |
|---|---|---|
| All coins | +196.5% | 1.628 |
| **Minus ZEC** | **+2.5%** | **1.020** |
| Minus ZEC + SUI | **-50.1%** | 0.606 |
| Minus top 5 (ZEC, SUI, ETC, XLM, IOTA) | -46.8% | 0.659 |

The top 5 trades made $3,264, which is **164% of the $1,989 net profit**. ZEC alone was about 92% of all profit: a single 85-day position that made +$1,829. **Two trades out of 219 are the strategy.** Without them, the rest is a slow bleed. At 6x, deleting ZEC *improves* the result (+13.3% to +29.7%), which means the numbers are noise.

The edge sits entirely in positions held 15+ days. Example: the 20%-margin run, 224 trades.

| Holding time | Trades | Net P&L |
|---|---|---|
| 15+ days | 56 | **+$10,141** |
| ≤1 day | 76 | **-$5,278** |

Every bucket shorter than 15 days lost money.

**Decision (2026-08-06): SHELVED.** Do not trade it.

### Not done

- Phases 1-3 (paper trading, execution, scheduling, watchdog).
- Slippage modelling. Only taker fees and funding are modelled.
- A point-in-time universe. Historical market-cap ranks are not recoverable: Signum's radar history only goes back to 2026-02-01, and its legacy rows have null ranks.
- Scripted, reproducible versions of the leverage and leave-one-out sweeps.
- The one idea the data supports: test a slower long exit, since longs exit on the outer band and die within a day.

## 6. Flaws and caveats

- **Leverage risk.** At 6x, a 16.7% adverse move liquidates a position. Liquidation also cut short the exact positions that carried the edge: ZEC is +$1,829 at 3x and does not appear among the 6x winners because it was liquidated.
- **Over-betting.** The 6% to 20% sizing increase was the single most destructive parameter. The same signals go from +51.8% to -69.2% (biased universe) purely through size.
- **LLM-driven execution risks.**
  - A natural-language prompt was misread (margin vs notional).
  - The LLM once mis-computed NAV by double-counting unrealized PnL. It reported ~$102 when the truth was ~$94.
  - The routine's health checks passed while every order was being dropped.
  - A prompt is not a tested specification. The spec also changed mid-run.
- **Tiny live sample.** 20 position opens over 3 weeks and ~$97 of capital say nothing statistically. The live result neither proves nor disproves an edge.
- **Backtest vs live gap.** Live P&L could not be reproduced because the config changed inside the window. Venue prices differ from Signum's data sources by ~0.06%. No slippage is modelled, and slippage matters on 3x-capped small caps.
- **Survivorship and look-ahead bias.** The universe is today's top 100. Removing recent listings only partly fixes it, so even the corrected numbers are an optimistic bound.
- **Overfitting and outlier dependence.** The best headline (+196.5%) depends on one 85-day ZEC trade. Several parameters were explored on the same 2-year, single-regime window.
- **Fees and funding.** Both are modelled (0.045% taker each side, real hourly funding). In the 20%-margin run, fees were $248 of the $574 net loss. That is material, but not the main driver.

## 7. Status

- **Original bot:** dead. Subscription expired 2026-07-26, bot disabled and routines stopped 2026-08-05, funds withdrawn from Hyperliquid 2026-08-09.
- **Rebuild:** shelved after Phase 0 on 2026-08-06. No live code exists, and there are no keys anywhere in this repo.
- **Reusable parts:** the free Hyperliquid candle/funding pipeline, a Gaussian Channel verified to 0.17% against Signum's published values, and one rule for any future strategy: **"delete the best two trades. Does it still make money?"**

## Disclaimer

Not financial advice. Educational record of a failed experiment, provided as-is with no warranty. Past backtest or live results do not predict future results. Trading leveraged derivatives can lose more than you expect, quickly.

## License

MIT. See [`LICENSE`](LICENSE). You need your own API keys and accounts for any service this code talks to. None are included.
