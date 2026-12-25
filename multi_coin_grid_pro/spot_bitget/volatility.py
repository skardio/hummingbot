"""Conservative, read-only evidence for a Bitget Spot pair-specific circuit break."""
from math import isfinite
from typing import Dict, Iterable, Optional, Tuple

Sample = Dict[str, Tuple[float, int]]


def ticker_sample(batch: dict, symbol: str, price: float, now: float, max_age_ms: int,
                  monitored: Iterable[str], references: Iterable[str]) -> Optional[Sample]:
    """Require the triggering price and comparison prices from one exchange batch."""
    if not isfinite(now) or not 0 < max_age_ms <= 35000:
        return None
    sample = {}
    for pair in set(references) | set(monitored) | {symbol}:
        try:
            last, ts = batch[pair.replace("-", "")]
            value, stamp = float(last), int(ts)
        except (KeyError, ValueError, TypeError, OverflowError):
            return None
        if not isfinite(value) or value <= 0 or not 0 <= now * 1000 - stamp <= max_age_ms:
            return None
        sample[pair] = (value, stamp)
    if sample[symbol][0] != price:
        return None
    stamps = [item[1] for item in sample.values()]
    if max(stamps) - min(stamps) > 2000:
        return None
    return sample


def isolation_check(history: list, symbol: str, references: set, window_seconds: int,
                    threshold_pct: float) -> Tuple[bool, str]:
    """Compare the full rolling range, including intermediate moves and reversals."""
    peers = references - {symbol}
    if symbol == "BTC-USDT" or "BTC-USDT" not in peers or len(peers) < 5:
        return False, "insufficient_references"
    samples = [row.get("market") for row in history]
    if len(samples) < 2 or not all(samples):
        return False, "missing_or_stale_batch"
    pairs = set(samples[0])
    if not peers <= pairs or symbol not in pairs or any(set(s) != pairs for s in samples):
        return False, "inconsistent_coverage"
    for pair in sorted(pairs):
        series = [sample[pair] for sample in samples]
        for (prev, start), (price, end) in zip(series, series[1:]):
            if end < start or (end == start and price != prev):
                return False, "inconsistent_time:" + pair
        elapsed = series[-1][1] - series[0][1]
        if not 0 < elapsed <= window_seconds * 1000:
            return False, "unconfirmed_window:" + pair
        if pair != symbol:
            low, high = min(series)[0], max(series)[0]
            limit = 1.0 if pair in peers else threshold_pct
            if (high - low) * 100 >= low * limit:
                return False, "peer_move:" + pair
    return True, "isolated"
