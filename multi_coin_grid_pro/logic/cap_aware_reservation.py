"""Shared quantized grid sizing for CAP-aware financial reservations."""
import math
from dataclasses import dataclass
from decimal import ROUND_CEILING, Decimal
from typing import Optional, Tuple

MIN_GRID_LEVELS = 3


@dataclass(frozen=True)
class CapAwareGridPlan:
    theoretical_grid_budget: Decimal
    level_count: int
    level_quote_amounts: Tuple[Decimal, ...]
    grid_range: Decimal
    buy_cap: Optional[int]
    effective_buy_cap: int
    executable_buy_levels: int
    financial_reservation: Decimal
    minimum_grid_budget: Decimal
    quote_amount_per_level: Decimal

    @property
    def reservation_difference(self) -> Decimal:
        return self.theoretical_grid_budget - self.financial_reservation


def _positive_decimal(value, name: str) -> Decimal:
    result = Decimal(str(value))
    if not result.is_finite() or result <= 0:
        raise ValueError(f"{name} must be positive and finite")
    return result


def _ceil_increment(amount: Decimal, increment: Decimal) -> Decimal:
    return Decimal(
        str(math.ceil(float(amount) / float(increment)))
    ) * increment


def _floor_increment(amount: Decimal, increment: Decimal) -> Decimal:
    return Decimal(
        str(math.floor(float(amount) / float(increment)))
    ) * increment


def spot_minimum_quote(rules, upper_price: Decimal) -> Decimal:
    """Kraken and OKX publish a base minimum. Cover it even at the highest BUY price."""
    price = _positive_decimal(upper_price, "upper_price")
    base = _positive_decimal(rules.min_order_size, "min_order_size")
    step = _positive_decimal(rules.min_base_amount_increment, "min_base_amount_increment")
    units = (base / step).to_integral_value(rounding=ROUND_CEILING)
    minimum = units * step * price
    for name in ("min_notional_size", "min_order_value"):
        value = Decimal(str(getattr(rules, name)))
        if not value.is_finite() or value < 0:
            raise ValueError(f"invalid {name}")
        minimum = max(minimum, value)
    return minimum


def minimum_quantized_level_quote(
    *,
    price: Decimal,
    min_order_amount_quote: Decimal,
    min_notional_size: Decimal,
    min_base_amount_increment: Decimal,
) -> Decimal:
    price = _positive_decimal(price, "price")
    min_order = _positive_decimal(min_order_amount_quote, "min_order_amount_quote")
    min_notional = _positive_decimal(min_notional_size, "min_notional_size")
    base_increment = _positive_decimal(
        min_base_amount_increment,
        "min_base_amount_increment",
    )
    required_notional = max(min_order, min_notional) * Decimal("1.05")
    required_base = max(
        required_notional / price,
        _ceil_increment(min_notional / price, base_increment),
    )
    quantized_base = _ceil_increment(required_base, base_increment)
    return quantized_base * price


def calculate_grid_plan(
    *,
    total_amount_quote: Decimal,
    min_order_amount_quote: Decimal,
    min_notional_size: Decimal,
    min_base_amount_increment: Decimal,
    min_price_increment: Decimal,
    start_price: Decimal,
    end_price: Decimal,
    min_spread_between_orders: Decimal,
    price: Decimal,
    planned_levels: int,
    buy_cap: Optional[int],
) -> CapAwareGridPlan:
    total = _positive_decimal(total_amount_quote, "total_amount_quote")
    price = _positive_decimal(price, "price")
    start = _positive_decimal(start_price, "start_price")
    end = _positive_decimal(end_price, "end_price")
    if start >= end:
        raise ValueError("start_price must be below end_price")
    if type(planned_levels) is not int or planned_levels < 1:
        raise ValueError("planned_levels must be a positive integer")
    if buy_cap is not None and (type(buy_cap) is not int or buy_cap < 1):
        raise ValueError("buy_cap must be a positive integer or None")

    base_increment = _positive_decimal(
        min_base_amount_increment,
        "min_base_amount_increment",
    )
    min_quote = minimum_quantized_level_quote(
        price=price,
        min_order_amount_quote=min_order_amount_quote,
        min_notional_size=min_notional_size,
        min_base_amount_increment=base_increment,
    )
    grid_range = (end - start) / start
    min_step = max(
        _positive_decimal(min_spread_between_orders, "min_spread_between_orders"),
        _positive_decimal(min_price_increment, "min_price_increment") / price,
    )
    max_possible_levels = int(total / min_quote)
    if max_possible_levels < 1:
        level_count = 1
        quote_per_level = min_quote
    else:
        max_levels_by_step = int(grid_range / min_step)
        level_count = min(max_possible_levels, max_levels_by_step, planned_levels)
        if level_count < 1:
            level_count = 1
        base_amount = max(
            min_quote / price,
            _floor_increment(
                total / (price * Decimal(str(level_count))),
                base_increment,
            ),
        )
        quote_per_level = base_amount * price
        level_count = min(
            level_count,
            int(total / quote_per_level),
        )
        level_count = max(1, level_count)

    amounts = tuple(quote_per_level for _ in range(level_count))
    effective_cap = buy_cap if buy_cap is not None else level_count
    executable = min(level_count, effective_cap)
    reservation = sum(
        sorted(amounts, reverse=True)[:executable],
        Decimal("0"),
    )
    return CapAwareGridPlan(
        theoretical_grid_budget=total,
        level_count=level_count,
        level_quote_amounts=amounts,
        grid_range=grid_range,
        buy_cap=buy_cap,
        effective_buy_cap=effective_cap,
        executable_buy_levels=executable,
        financial_reservation=reservation,
        minimum_grid_budget=min_quote * Decimal(str(MIN_GRID_LEVELS)),
        quote_amount_per_level=quote_per_level,
    )


def financial_reservation_for_levels(
    level_quote_amounts: Tuple[Decimal, ...],
    buy_cap: Optional[int],
) -> Decimal:
    if not level_quote_amounts:
        raise ValueError("level_quote_amounts must not be empty")
    for amount in level_quote_amounts:
        if Decimal(str(amount)) <= 0:
            raise ValueError("level quote amounts must be positive")
    if buy_cap is not None and (type(buy_cap) is not int or buy_cap < 1):
        raise ValueError("buy_cap must be a positive integer or None")
    executable = len(level_quote_amounts) if buy_cap is None else min(
        len(level_quote_amounts),
        buy_cap,
    )
    return sum(
        sorted((Decimal(str(value)) for value in level_quote_amounts), reverse=True)[:executable],
        Decimal("0"),
    )
