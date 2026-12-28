from __future__ import annotations

from math import comb

from .models import Combination, Draw

PRIZE_CATEGORIES = (
    (5, 2),
    (5, 1),
    (5, 0),
    (4, 2),
    (4, 1),
    (4, 0),
    (3, 2),
    (3, 1),
    (3, 0),
    (2, 2),
    (2, 1),
    (1, 2),
)


def combination_matches(
    main_numbers: tuple[int, ...],
    euro_numbers: tuple[int, ...],
    draw_main: tuple[int, ...],
    draw_euro: tuple[int, ...],
) -> tuple[int, int]:
    return (
        len(set(main_numbers).intersection(draw_main)),
        len(set(euro_numbers).intersection(draw_euro)),
    )


def ticket_matches(ticket: Combination, draw_main: tuple[int, ...], draw_euro: tuple[int, ...]) -> tuple[int, int]:
    return combination_matches(
        ticket.main_numbers,
        ticket.euro_numbers,
        draw_main,
        draw_euro,
    )


def draw_matches(ticket: Combination, draw: Draw) -> tuple[int, int]:
    return ticket_matches(ticket, draw.main_numbers, draw.euro_numbers)


def prize_category(matches: tuple[int, int]) -> tuple[int, int] | None:
    return matches if matches in PRIZE_CATEGORIES else None


def prize_probability(
    main_matches: int,
    euro_matches: int,
    euro_pool_size: int = 12,
) -> float:
    if euro_pool_size not in {8, 10, 12}:
        raise ValueError("euro_pool_size must be one of 8, 10 or 12")
    if (main_matches, euro_matches) not in PRIZE_CATEGORIES:
        return 0.0
    main_probability = (
        comb(5, main_matches) * comb(45, 5 - main_matches) / comb(50, 5)
    )
    euro_probability = (
        comb(2, euro_matches)
        * comb(euro_pool_size - 2, 2 - euro_matches)
        / comb(euro_pool_size, 2)
    )
    return main_probability * euro_probability


def analytical_prize_probabilities(
    euro_pool_size: int = 12,
) -> dict[tuple[int, int], float]:
    return {
        category: prize_probability(*category, euro_pool_size=euro_pool_size)
        for category in PRIZE_CATEGORIES
    }
