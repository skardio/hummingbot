from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from typing import Iterable

FIRST_DRAW = date(2012, 3, 23)


@dataclass(frozen=True)
class RulePeriod:
    start: date
    end: date | None
    euro_pool_size: int

    def contains(self, draw_date: date) -> bool:
        return draw_date >= self.start and (self.end is None or draw_date <= self.end)


RULE_PERIODS = (
    RulePeriod(FIRST_DRAW, date(2014, 10, 9), 8),
    RulePeriod(date(2014, 10, 10), date(2022, 3, 24), 10),
    RulePeriod(date(2022, 3, 25), None, 12),
)


def euro_pool_size(draw_date: date) -> int:
    for period in RULE_PERIODS:
        if period.contains(draw_date):
            return period.euro_pool_size
    raise ValueError(f"Eurojackpot had not started on {draw_date.isoformat()}")


def is_scheduled_draw_date(draw_date: date) -> bool:
    if draw_date < FIRST_DRAW:
        return False
    if draw_date.weekday() == 4:
        return True
    return draw_date >= date(2022, 3, 29) and draw_date.weekday() == 1


def expected_draw_dates(
    start: date = FIRST_DRAW,
    end: date | None = None,
) -> list[date]:
    start = max(start, FIRST_DRAW)
    end = end or date.today()
    if start > end:
        return []

    dates: list[date] = []
    current = start
    while current <= end:
        if is_scheduled_draw_date(current):
            dates.append(current)
        current += timedelta(days=1)
    return dates


def validate_draw_numbers(
    draw_date: date,
    main_numbers: Iterable[int],
    euro_numbers: Iterable[int],
) -> None:
    main = tuple(main_numbers)
    euros = tuple(euro_numbers)
    if draw_date < FIRST_DRAW or not is_scheduled_draw_date(draw_date):
        raise ValueError(f"{draw_date.isoformat()} is not a scheduled Eurojackpot draw date")
    if len(main) != 5 or tuple(sorted(main)) != main or len(set(main)) != 5:
        raise ValueError(f"Invalid main numbers for {draw_date.isoformat()}: {main}")
    if any(number < 1 or number > 50 for number in main):
        raise ValueError(f"Main numbers outside 1-50 for {draw_date.isoformat()}: {main}")
    pool_size = euro_pool_size(draw_date)
    if len(euros) != 2 or tuple(sorted(euros)) != euros or len(set(euros)) != 2:
        raise ValueError(f"Invalid Euro numbers for {draw_date.isoformat()}: {euros}")
    if any(number < 1 or number > pool_size for number in euros):
        raise ValueError(
            f"Euro numbers outside 1-{pool_size} for {draw_date.isoformat()}: {euros}"
        )
