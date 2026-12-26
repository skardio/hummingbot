"""Entry-only checks for Bitget V2 spot books. No I/O, retries or order actions."""
import time
from decimal import Decimal
from itertools import islice


def book_time_ms(book) -> int:
    # Only Bitget V2 uses exchange epoch milliseconds for both of these IDs.
    snapshot = book.snapshot_uid
    diff = book.last_diff_uid
    if type(snapshot) is not int or snapshot <= 0 or type(diff) is not int or diff < 0:
        raise ValueError("invalid Bitget book timestamp")
    return max(snapshot, diff)


def _positive(value) -> Decimal:
    number = Decimal(str(value))
    if not number.is_finite() or number <= 0:
        raise ValueError("invalid positive value")
    return number


def _side(entries, limit, bids):
    rows = list(islice(entries, limit))
    if not rows:
        raise ValueError("missing side")
    previous = None
    for row in rows:
        price = _positive(row.price)
        _positive(row.amount)
        if previous is not None and (price >= previous if bids else price <= previous):
            raise ValueError("unordered depth")
        previous = price
    return rows


def check_book(connector, symbol, policy, notional):
    """Raise on missing/invalid evidence. A callable supplies the final sized quote at this mid."""
    # Lazy import avoids a circular import through controllers.__init__ during executor startup.
    from multi_coin_grid_pro.controllers.utils.liquidity_proxy import calculate_orderbook_depth

    book = connector.get_order_book(symbol)
    stamp = book_time_ms(book)
    age = int(time.time() * 1000) - stamp
    if age < 0 or age > _positive(policy["max_age_ms"]):
        raise ValueError(f"stale or future book age_ms={age}")
    limit = policy["depth_levels"]
    if type(limit) is not int or limit < 1:
        raise ValueError("invalid level limit")
    bids = _side(book.bid_entries(), limit, True)
    asks = _side(book.ask_entries(), limit, False)
    bid, ask = _positive(bids[0].price), _positive(asks[0].price)
    if bid >= ask or book_time_ms(book) != stamp:
        raise ValueError("crossed or changed book")
    mid = (bid + ask) / 2
    metrics = calculate_orderbook_depth(
        bids, asks, mid, pct_range=float(_positive(policy["depth_pct_range"])), max_levels=limit,
    )
    target = _positive(notional(mid) if callable(notional) else notional)
    required = target * _positive(policy["min_depth_multiplier"])
    if metrics.depth_score < required:
        raise ValueError(f"thin book depth={metrics.depth_score} required={required}")


def capped_quote(count, per_level, cap):
    """Upper bound in planned quote across the executor's BUY slots."""
    if type(count) is not int or count < 1:
        raise ValueError("invalid level count")
    if cap is not None:
        if type(cap) is not int or cap < 1:
            raise ValueError("invalid BUY cap")
        count = min(count, cap)
    return _positive(per_level) * count
