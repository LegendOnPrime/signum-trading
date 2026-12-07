"""Fetch free market data from Hyperliquid's public info API (no keys required)."""
import time
import requests

INFO_URL = "https://api.hyperliquid.xyz/info"


def _post(body: dict, max_retries: int = 5):
    """POST to the info endpoint with exponential backoff on 429 (rate limit)."""
    delay = 1.0
    for attempt in range(max_retries):
        resp = requests.post(INFO_URL, json=body, timeout=15)
        if resp.status_code == 429:
            time.sleep(delay)
            delay *= 2
            continue
        resp.raise_for_status()
        return resp.json()
    resp.raise_for_status()  # exhausted retries, raise the last 429
    return resp.json()


def get_perp_universe() -> list[str]:
    """Return the list of coin symbols with a live perp market on Hyperliquid."""
    universe = _post({"type": "meta"})["universe"]
    return [c["name"] for c in universe if not c.get("isDelisted")]


def get_max_leverage() -> dict[str, int]:
    """coin -> Hyperliquid's per-asset maximum leverage.

    Leverage is NOT uniform across markets: majors allow 40x while small caps
    are capped at 3x. The bot logs show fills at 3x (CAKE, SKY, AERO, BSV), 5x
    and 6x for exactly this reason, so modelling a flat 6x both oversizes
    positions and puts the liquidation price at the wrong distance.
    """
    universe = _post({"type": "meta"})["universe"]
    return {c["name"]: int(c["maxLeverage"]) for c in universe if not c.get("isDelisted")}


def get_candles(coin: str, interval: str, start_ms: int, end_ms: int) -> list[dict]:
    """Fetch OHLCV candles for one coin. interval e.g. '1d', '4h', '1h'."""
    body = {
        "type": "candleSnapshot",
        "req": {"coin": coin, "interval": interval, "startTime": start_ms, "endTime": end_ms},
    }
    return _post(body)


def get_candles_chunked(coin: str, interval: str, start_ms: int, end_ms: int, chunk_days: int = 400) -> list[dict]:
    """Hyperliquid caps candle responses (~5000 bars); page through in chunks for long ranges."""
    chunk_ms = chunk_days * 86_400_000
    out: list[dict] = []
    cursor = start_ms
    while cursor < end_ms:
        chunk_end = min(cursor + chunk_ms, end_ms)
        batch = get_candles(coin, interval, cursor, chunk_end)
        out.extend(batch)
        cursor = chunk_end
        time.sleep(0.5)  # be polite to the public endpoint (rate-limited empirically)
    # de-dupe by open time in case chunk boundaries overlap
    seen = set()
    deduped = []
    for c in out:
        if c["t"] not in seen:
            seen.add(c["t"])
            deduped.append(c)
    return sorted(deduped, key=lambda c: c["t"])


def get_funding_history(coin: str, start_ms: int, end_ms: int, chunk_days: int = 18) -> list[dict]:
    """Hourly funding rate history for a coin. Returns [{coin, fundingRate, premium, time}, ...].

    Gotcha: this endpoint silently caps at 500 rows per call regardless of the
    requested range (confirmed empirically: a 30-day/~720h request returned
    exactly 500). chunk_days=18 (~432h) stays safely under that per request.
    """
    chunk_ms = chunk_days * 86_400_000
    out: list[dict] = []
    cursor = start_ms
    while cursor < end_ms:
        chunk_end = min(cursor + chunk_ms, end_ms)
        body = {"type": "fundingHistory", "coin": coin, "startTime": cursor, "endTime": chunk_end}
        out.extend(_post(body))
        cursor = chunk_end
        time.sleep(0.5)
    seen = set()
    deduped = []
    for f in out:
        if f["time"] not in seen:
            seen.add(f["time"])
            deduped.append(f)
    return sorted(deduped, key=lambda f: f["time"])


if __name__ == "__main__":
    universe = get_perp_universe()
    print(f"{len(universe)} perp markets live on Hyperliquid, e.g.: {universe[:10]}")

    now = int(time.time() * 1000)
    two_years_ms = 2 * 365 * 86_400_000
    candles = get_candles_chunked("BTC", "1d", now - two_years_ms, now)
    print(f"BTC 1d candles fetched: {len(candles)}")
    print("first:", candles[0])
    print("last:", candles[-1])

    funding = get_funding_history("BTC", now - 30 * 86_400_000, now)
    print(f"\nBTC funding rows (last 30d): {len(funding)}")
    print("sample:", funding[-1])
